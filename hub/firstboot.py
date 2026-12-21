"""The hub's boot service (docs/hub.md "Flash an SD card"): it runs on the Pi itself, not in a container.

The SD-card image (deploy/hub/image/) is the same for every hub. What makes a card one hub is
`factory.json` (serial + factory secret), written onto the card's FAT boot partition at stocking
time by `tools/stock_hub.py --boot-dir`. On every boot this:

  1. takes factory.json off the boot partition into deploy/hub/config/ (root only, mode 600) and
     deletes it from the FAT partition, which anyone with a card reader can read;
  2. names the Pi after its hub serial (`hub-a2b3c4` -> http://hub-a2b3c4.local/);
  3. writes config/hub.yaml from hub.example.yaml (Ethernet, or Wi-Fi if there is no cable);
  4. loads any container images shipped on the card, then runs `./hubctl setup`, which finds the
     radios, writes the configs and starts compose with the profiles it chose.

After the first good run it only checks the USB serial ports: a radio plugged in or taken out
(udev starts the rescan unit) runs setup again.

Errors never become a restart loop: a card with no factory.json (and no hub key) is a state, shown
on a status page on port 80 and in the journal, until the card is fixed. A failure that may pass
(no internet yet for the first image pull) exits 1, and systemd tries again after two minutes.

    python3 -m hub.firstboot boot       # microscale-hub.service, every boot
    python3 -m hub.firstboot rescan     # microscale-hub-rescan.service, from the udev rule
    python3 -m hub.firstboot status     # what state the hub is in

Only the standard library: it runs on Raspberry Pi OS's own python3.
"""
from __future__ import annotations

import argparse
import fcntl
import html
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

Runner = Callable[..., subprocess.CompletedProcess]

RADIO_SERVICES = ["zigbee2mqtt", "otbr", "lora-bridge"]      # the containers that hold a serial port


class HubError(Exception):
    """A state the hub cannot leave by itself: someone has to fix the card."""


@dataclass
class Paths:
    root: Path = Path("/")

    def _r(self, p: str) -> Path:
        return self.root / p.lstrip("/")

    @property
    def boot(self) -> Path:
        """Bookworm mounts the FAT partition at /boot/firmware; older releases at /boot."""
        fw = self._r("/boot/firmware")
        return fw if fw.is_dir() else self._r("/boot")

    @property
    def bundle(self) -> Path:
        return self._r("/opt/microscale-hub")

    @property
    def deploy(self) -> Path:
        return self.bundle / "deploy" / "hub"

    @property
    def config(self) -> Path:
        return self.deploy / "config"

    @property
    def images(self) -> Path:
        return self.bundle / "images"

    @property
    def state_dir(self) -> Path:
        return self._r("/var/lib/microscale-hub")

    @property
    def by_id(self) -> Path:
        return self._r("/dev/serial/by-id")

    @property
    def etc(self) -> Path:
        return self._r("/etc")

    @property
    def net(self) -> Path:
        return self._r("/sys/class/net")


def _log(msg: str) -> None:
    print(f"microscale-hub: {msg}", flush=True)


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:  # noqa: ANN003
    return subprocess.run(cmd, check=True, **kw)


# ── factory.json ─────────────────────────────────────────────────────────────

def _read_factory(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise HubError(f"{path.name} on the card cannot be read ({type(e).__name__}): stock the card again") from e
    if not (isinstance(data, dict) and isinstance(data.get("serial"), str) and data["serial"]
            and isinstance(data.get("secret"), str) and data["secret"]):
        raise HubError(f"{path.name} on the card has no serial and secret: stock the card again")
    return data


def _write_private(path: Path, text: str) -> None:
    """Write so the file is never readable by anyone but root, not even for a moment."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _fsync_dir(d: Path) -> None:
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def take_factory(paths: Paths) -> str | None:
    """Move factory.json off the boot partition. Returns the hub serial (None: a hub key was put in
    by hand, so there is no serial to go by)."""
    on_card = paths.boot / "factory.json"
    kept = paths.config / "factory.json"
    paths.config.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.config, 0o700)
    if on_card.exists():
        new = _read_factory(on_card)
        if kept.exists():
            old = _read_factory(kept)
            if old["serial"] != new["serial"]:
                raise HubError(f"this card is already hub {old['serial']}, and a factory.json for "
                               f"{new['serial']} was put on it: re-flash the card before stocking it again")
        else:
            _write_private(kept, json.dumps({"serial": new["serial"], "secret": new["secret"]}) + "\n")
        on_card.unlink()
        _fsync_dir(on_card.parent)
        _log(f"factory.json for hub {new['serial']} moved off the boot partition")
        return new["serial"]
    if kept.exists():
        os.chmod(kept, 0o600)
        return _read_factory(kept)["serial"]
    key = paths.config / "hub.key"
    if key.exists() and key.read_text().strip():
        os.chmod(key, 0o600)
        return None
    raise HubError("no factory.json on the card: this card was flashed but never stocked. Put the card in "
                   "a computer, run tools/stock_hub.py --boot-dir <its boot partition>, then boot again")


# ── hostname ─────────────────────────────────────────────────────────────────

def hostname_for(serial: str) -> str:
    """The hub serial as a hostname: `hub-a2b3c4` stays as it is; anything else is made legal."""
    name = re.sub(r"[^a-z0-9-]+", "-", serial.lower()).strip("-")
    name = re.sub(r"-{2,}", "-", name)
    if not name:
        raise HubError(f"the hub serial {serial!r} gives no usable hostname")
    if not name.startswith("hub"):
        name = f"hub-{name}"
    return name[:63].rstrip("-")


def set_hostname(paths: Paths, name: str, run: Runner) -> bool:
    """Returns True when it changed anything."""
    host_file = paths.etc / "hostname"
    old = host_file.read_text().strip() if host_file.exists() else ""
    hosts = paths.etc / "hosts"
    lines = hosts.read_text().splitlines() if hosts.exists() else ["127.0.0.1\tlocalhost"]
    want = f"127.0.1.1\t{name}"
    new_lines = [want if ln.startswith("127.0.1.1") else ln for ln in lines]
    if want not in new_lines:
        new_lines.append(want)
    if old == name and new_lines == lines:
        return False
    host_file.parent.mkdir(parents=True, exist_ok=True)
    host_file.write_text(name + "\n")
    hosts.write_text("\n".join(new_lines) + "\n")
    run(["hostname", name])
    run(["systemctl", "try-restart", "avahi-daemon.service"])       # so <name>.local answers now
    _log(f"hostname is now {name} (http://{name}.local/)")
    return True


# ── hub.yaml ─────────────────────────────────────────────────────────────────

def uplink(paths: Paths) -> str:
    """eth0 when a cable is in, else wlan0 when the Pi has Wi-Fi; eth0 otherwise."""
    def carrier(iface: str) -> bool:
        try:
            return (paths.net / iface / "carrier").read_text().strip() == "1"
        except OSError:
            return False
    if carrier("eth0"):
        return "eth0"
    if (paths.net / "wlan0").exists():
        return "wlan0"
    return "eth0"


def ensure_hub_yaml(paths: Paths) -> Path:
    target = paths.config / "hub.yaml"
    if target.exists():
        return target
    text = (paths.deploy / "hub.example.yaml").read_text()
    iface = uplink(paths)
    text = re.sub(r"(?m)^interface:\s*\S+", f"interface: {iface}", text, count=1)
    target.write_text(text)
    _log(f"wrote config/hub.yaml (interface {iface})")
    return target


# ── state, status page ───────────────────────────────────────────────────────

def ports_now(paths: Paths) -> list[str]:
    try:
        return sorted(p.name for p in paths.by_id.iterdir())
    except OSError:
        return []


def read_state(paths: Paths) -> dict:
    try:
        return json.loads((paths.state_dir / "state.json").read_text())
    except (OSError, ValueError):
        return {}


STATUS_PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta http-equiv="refresh" content="30"><title>Microscale hub: {title}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:40em;margin:2em auto;padding:0 1em}}
.s{{padding:1em;border-radius:6px;background:{bg}}}</style></head><body>
<h1>Microscale hub {hub}</h1><div class="s"><b>{title}</b><p>{message}</p></div>
<p>Updated {at}. This page refreshes itself.</p></body></html>
"""


def write_state(paths: Paths, state: str, message: str, **extra) -> dict:  # noqa: ANN003
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    data = {**read_state(paths), "state": state, "message": message,
            "at": time.strftime("%Y-%m-%d %H:%M:%S %Z"), **extra}
    (paths.state_dir / "state.json").write_text(json.dumps(data, indent=1) + "\n")
    page = paths.state_dir / "status" / "index.html"
    page.parent.mkdir(parents=True, exist_ok=True)
    title = {"error": "Needs attention", "retrying": "Starting: waiting to try again",
             "running": "Running"}.get(state, state)
    bg = {"error": "#fde2e1", "retrying": "#fff4d6"}.get(state, "#e3f4e6")
    page.write_text(STATUS_PAGE.format(title=html.escape(title), message=html.escape(message),
                                       hub=html.escape(data.get("serial") or ""), at=html.escape(data["at"]),
                                       bg=bg))
    return data


def _status_page(run: Runner, on: bool) -> None:
    """A small page on port 80 while the LAN dashboard is not up; nginx needs the port after."""
    try:
        run(["systemctl", "start" if on else "stop", "microscale-hub-status.service"])
    except (subprocess.CalledProcessError, OSError):
        pass


# ── the steps ────────────────────────────────────────────────────────────────

def load_images(paths: Paths, run: Runner) -> list[str]:
    """Images the build put on the card (deploy/hub/image/build.sh --images): loaded once, then deleted."""
    loaded = []
    if not paths.images.is_dir():
        return loaded
    for tar in sorted(paths.images.glob("*.tar")):
        run(["docker", "load", "-i", str(tar)])
        tar.unlink()
        loaded.append(tar.name)
        _log(f"loaded the container image {tar.name}")
    return loaded


def run_setup(paths: Paths, run: Runner) -> None:
    env = {**os.environ, "HUBCTL_NO_BUILD": "1"}       # the image from the card, if it shipped one
    run([str(paths.deploy / "hubctl"), "setup"], cwd=str(paths.deploy), env=env)


def first_boot(paths: Paths, run: Runner) -> int:
    try:
        serial = take_factory(paths)
    except HubError as e:
        write_state(paths, "error", str(e))
        _log(f"ERROR: {e}")
        _status_page(run, True)
        return 0                                  # a card to fix, not a failure to retry
    if serial:
        set_hostname(paths, hostname_for(serial), run)
    ensure_hub_yaml(paths)
    try:
        load_images(paths, run)
        _status_page(run, False)
        run_setup(paths, run)
    except (subprocess.CalledProcessError, OSError) as e:
        msg = (f"setup did not finish ({e}). The first start needs the internet to fetch the hub's "
               f"programs: check the network cable or Wi-Fi. Trying again in two minutes.")
        write_state(paths, "retrying", msg, serial=serial)
        _log(msg)
        _status_page(run, True)
        return 1
    (paths.state_dir / "setup-done").write_text(time.strftime("%Y-%m-%dT%H:%M:%S%z") + "\n")
    write_state(paths, "running", "The hub is running. Open the LAN dashboard with the link setup printed "
                "(sudo journalctl -u microscale-hub), or from Forge.", serial=serial, ports=ports_now(paths))
    _log("first start done")
    return 0


def rescan(paths: Paths, run: Runner, settle: float = 3.0) -> int:
    """A USB serial port came or went: run setup again if the set of ports changed."""
    if not (paths.state_dir / "setup-done").exists():
        return 0                                  # the boot service is still on it; it probes at the end
    if settle:
        time.sleep(settle)                        # a stick with two ports shows them one after the other
    now = ports_now(paths)
    if now == read_state(paths).get("ports"):
        return 0
    _log(f"serial ports changed ({', '.join(now) or 'none'}): finding the radios again")
    try:
        # free the radios' ports first, so setup's probes do not talk over a running coordinator
        run(["docker", "compose", "stop", *RADIO_SERVICES], cwd=str(paths.deploy))
        run_setup(paths, run)
    except (subprocess.CalledProcessError, OSError) as e:
        write_state(paths, "running", f"setup after a radio change failed ({e}); the hub runs as before")
        _log(f"ERROR: setup after a radio change failed: {e}")
        return 1
    write_state(paths, "running", "The hub is running.", ports=now)
    return 0


def boot(paths: Paths, run: Runner) -> int:
    if (paths.state_dir / "setup-done").exists():
        # a card already set up: a factory.json put back on it is still taken off the FAT partition
        if (paths.boot / "factory.json").exists():
            try:
                take_factory(paths)
            except HubError as e:
                write_state(paths, "running", str(e))
                _log(f"ERROR: {e}")
        return rescan(paths, run, settle=0)
    return first_boot(paths, run)


def _locked(paths: Paths, fn: Callable[[], int]) -> int:
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    with open(paths.state_dir / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)          # boot and a hot-plug rescan never run together
        return fn()


def main(argv: list[str] | None = None, run: Runner = _run) -> int:
    ap = argparse.ArgumentParser(description="The Microscale hub's boot service")
    ap.add_argument("action", choices=["boot", "rescan", "status"])
    ap.add_argument("--root", type=Path, default=Path("/"), help="for tests: a directory standing for /")
    ap.add_argument("--settle", type=float, default=3.0)
    args = ap.parse_args(argv)
    paths = Paths(args.root)
    if args.action == "status":
        print(json.dumps(read_state(paths) or {"state": "not started"}, indent=1))
        return 0
    if args.action == "boot":
        return _locked(paths, lambda: boot(paths, run))
    return _locked(paths, lambda: rescan(paths, run, args.settle))


if __name__ == "__main__":
    sys.exit(main())
