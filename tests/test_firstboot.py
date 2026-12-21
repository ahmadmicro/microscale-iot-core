"""The SD-card image's boot service (hub/firstboot.py, deploy/hub/image/): run against a temp
directory standing for the Pi's /, with docker, systemctl and hostname stubbed on PATH. Also
stock_hub --boot-dir, the units and udev rule, and the image build's own check."""
import json
import os
import shutil
import stat
import subprocess
import sys

import pytest

from conftest import ROOT

sys.path.insert(0, str(ROOT))

from hub import firstboot  # noqa: E402
from tools import stock_hub  # noqa: E402

IMAGE = ROOT / "deploy" / "hub" / "image"
SECRET = "factory-secret-for-tests-only"


@pytest.fixture()
def pi(tmp_path):
    """A fake Pi root: boot partition, the bundle, /etc, a cable in eth0, stub commands on PATH."""
    root = tmp_path / "root"
    boot = root / "boot" / "firmware"
    boot.mkdir(parents=True)
    (boot / "config.txt").write_text("")
    (boot / "cmdline.txt").write_text("console=tty1 root=PARTUUID=x rootwait\n")
    (boot / "microscale-hub.txt").write_text("hub image\n")
    deploy = root / "opt" / "microscale-hub" / "deploy" / "hub"
    (deploy / "config").mkdir(parents=True)
    shutil.copy(ROOT / "deploy" / "hub" / "hub.example.yaml", deploy / "hub.example.yaml")
    log = tmp_path / "calls.log"
    # hubctl stand-in: records how it was called; fails while FAIL_SETUP exists
    hubctl = deploy / "hubctl"
    hubctl.write_text(f'#!/bin/sh\n[ -e "{tmp_path}/FAIL_SETUP" ] && exit 3\n'
                      f'echo "hubctl $* cwd=$(pwd) nobuild=$HUBCTL_NO_BUILD" >> "{log}"\n')
    hubctl.chmod(0o755)
    etc = root / "etc"
    etc.mkdir()
    (etc / "hostname").write_text("raspberrypi\n")
    (etc / "hosts").write_text("127.0.0.1\tlocalhost\n::1\t\tlocalhost\n127.0.1.1\traspberrypi\n")
    eth = root / "sys" / "class" / "net" / "eth0"
    eth.mkdir(parents=True)
    (eth / "carrier").write_text("1\n")
    (root / "sys" / "class" / "net" / "wlan0").mkdir()
    (root / "dev" / "serial" / "by-id").mkdir(parents=True)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for cmd in ("docker", "systemctl", "hostname"):
        (bin_ / cmd).write_text(f'#!/bin/sh\necho "{cmd} $*" >> "{log}"\n')
        (bin_ / cmd).chmod(0o755)
    old = os.environ["PATH"]
    os.environ["PATH"] = f"{bin_}:{old}"
    yield {"root": root, "boot": boot, "deploy": deploy, "config": deploy / "config", "log": log,
           "tmp": tmp_path, "etc": etc, "by_id": root / "dev" / "serial" / "by-id"}
    os.environ["PATH"] = old


def calls(pi) -> list[str]:
    return pi["log"].read_text().splitlines() if pi["log"].exists() else []


def boot(pi, *extra) -> int:
    return firstboot.main(["boot", "--root", str(pi["root"]), *extra])


def put_factory(pi, serial="hub-a2b3c4", secret=SECRET):
    (pi["boot"] / "factory.json").write_text(json.dumps({"serial": serial, "secret": secret}) + "\n")


def state(pi) -> dict:
    return json.loads((pi["root"] / "var" / "lib" / "microscale-hub" / "state.json").read_text())


# ── the first boot ───────────────────────────────────────────────────────────


def test_first_boot_moves_factory_names_the_pi_and_runs_setup(pi, capsys):
    put_factory(pi)
    assert boot(pi) == 0
    kept = pi["config"] / "factory.json"
    assert not (pi["boot"] / "factory.json").exists()                 # gone from the FAT partition
    assert json.loads(kept.read_text()) == {"serial": "hub-a2b3c4", "secret": SECRET}
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert stat.S_IMODE(pi["config"].stat().st_mode) == 0o700
    assert not list(pi["config"].glob("*.tmp"))
    assert (pi["etc"] / "hostname").read_text() == "hub-a2b3c4\n"
    hosts = (pi["etc"] / "hosts").read_text().splitlines()
    assert "127.0.1.1\thub-a2b3c4" in hosts and "127.0.0.1\tlocalhost" in hosts
    assert not any("raspberrypi" in h for h in hosts)
    hub_yaml = (pi["config"] / "hub.yaml").read_text()
    assert "\ninterface: eth0" in hub_yaml and "lora:" in hub_yaml   # the example, kept whole
    log = calls(pi)
    assert "hostname hub-a2b3c4" in log
    assert f"hubctl setup cwd={pi['deploy']} nobuild=1" in log
    assert "systemctl stop microscale-hub-status.service" in log     # nginx needs port 80
    assert (pi["root"] / "var" / "lib" / "microscale-hub" / "setup-done").exists()
    assert state(pi)["state"] == "running" and state(pi)["serial"] == "hub-a2b3c4"
    out = capsys.readouterr().out
    assert SECRET not in out and SECRET not in json.dumps(state(pi))


def test_wifi_only_pi_gets_wlan0(pi):
    (pi["root"] / "sys" / "class" / "net" / "eth0" / "carrier").write_text("0\n")
    put_factory(pi)
    assert boot(pi) == 0
    assert "\ninterface: wlan0" in (pi["config"] / "hub.yaml").read_text()


def test_second_boot_changes_nothing(pi):
    put_factory(pi)
    assert boot(pi) == 0
    kept = (pi["config"] / "factory.json").read_text()
    pi["log"].unlink()
    assert boot(pi) == 0
    assert calls(pi) == []                         # no hostname, no setup: nothing changed
    assert (pi["config"] / "factory.json").read_text() == kept
    assert (pi["etc"] / "hostname").read_text() == "hub-a2b3c4\n"


def test_same_factory_put_back_is_taken_off_again(pi):
    put_factory(pi)
    boot(pi)
    put_factory(pi)
    assert boot(pi) == 0
    assert not (pi["boot"] / "factory.json").exists()


def test_a_second_hub_factory_on_a_used_card_is_refused(pi):
    put_factory(pi)
    boot(pi)
    put_factory(pi, serial="hub-zzzzzz", secret="other-secret")
    assert boot(pi) == 0
    assert json.loads((pi["config"] / "factory.json").read_text())["serial"] == "hub-a2b3c4"
    assert "already hub hub-a2b3c4" in state(pi)["message"]
    assert "other-secret" not in json.dumps(state(pi))


def test_missing_factory_is_a_state_not_a_crash_loop(pi, capsys):
    assert boot(pi) == 0                           # exit 0: systemd does not restart it
    st = state(pi)
    assert st["state"] == "error" and "no factory.json" in st["message"]
    page = (pi["root"] / "var" / "lib" / "microscale-hub" / "status" / "index.html").read_text()
    assert "Needs attention" in page and "stock_hub.py --boot-dir" in page
    assert "systemctl start microscale-hub-status.service" in calls(pi)
    assert not any(c.startswith("hubctl") for c in calls(pi))
    assert not (pi["root"] / "var" / "lib" / "microscale-hub" / "setup-done").exists()
    assert "ERROR: no factory.json" in capsys.readouterr().out
    # the card is fixed and the Pi booted again: it carries on
    put_factory(pi)
    assert boot(pi) == 0 and state(pi)["state"] == "running"


def test_unreadable_factory_is_reported(pi):
    (pi["boot"] / "factory.json").write_text("{not json")
    assert boot(pi) == 0
    assert state(pi)["state"] == "error" and "cannot be read" in state(pi)["message"]
    assert (pi["boot"] / "factory.json").exists()  # left for someone to look at


def test_hand_issued_hub_key_needs_no_factory(pi):
    (pi["config"] / "hub.key").write_text("hk_for_tests\n")
    assert boot(pi) == 0
    assert stat.S_IMODE((pi["config"] / "hub.key").stat().st_mode) == 0o600
    assert (pi["etc"] / "hostname").read_text() == "raspberrypi\n"   # no serial to name it after
    assert state(pi)["state"] == "running"


def test_setup_failure_retries_through_systemd(pi):
    put_factory(pi)
    (pi["tmp"] / "FAIL_SETUP").write_text("")
    assert boot(pi) == 1                           # Restart=on-failure tries again
    assert state(pi)["state"] == "retrying" and "internet" in state(pi)["message"]
    assert not (pi["boot"] / "factory.json").exists()                  # already safe in config/
    assert "systemctl start microscale-hub-status.service" in calls(pi)
    (pi["tmp"] / "FAIL_SETUP").unlink()
    assert boot(pi) == 0 and state(pi)["state"] == "running"


def test_shipped_images_are_loaded_once(pi):
    put_factory(pi)
    images = pi["root"] / "opt" / "microscale-hub" / "images"
    images.mkdir()
    (images / "microscale-hub.tar").write_bytes(b"x")
    assert boot(pi) == 0
    assert f"docker load -i {images / 'microscale-hub.tar'}" in calls(pi)
    assert not (images / "microscale-hub.tar").exists()


# ── hot-plug ─────────────────────────────────────────────────────────────────


def rescan(pi) -> int:
    return firstboot.main(["rescan", "--root", str(pi["root"]), "--settle", "0"])


def test_radio_plugged_in_later_runs_setup_again(pi):
    put_factory(pi)
    boot(pi)
    pi["log"].unlink()
    assert rescan(pi) == 0
    assert calls(pi) == []                         # same ports: nothing to do
    (pi["by_id"] / "usb-SONOFF_Zigbee_Dongle-if00-port0").symlink_to("../../ttyUSB0")
    assert rescan(pi) == 0
    log = calls(pi)
    assert log[0] == "docker compose stop zigbee2mqtt otbr lora-bridge"  # free the ports before probing
    assert log[1].startswith("hubctl setup")
    assert state(pi)["ports"] == ["usb-SONOFF_Zigbee_Dongle-if00-port0"]
    pi["log"].unlink()
    assert rescan(pi) == 0 and calls(pi) == []
    (pi["by_id"] / "usb-SONOFF_Zigbee_Dongle-if00-port0").unlink()   # taken out: run again
    assert rescan(pi) == 0 and any(c.startswith("hubctl setup") for c in calls(pi))


def test_radio_plugged_while_off_is_found_at_boot(pi):
    put_factory(pi)
    boot(pi)
    pi["log"].unlink()
    (pi["by_id"] / "usb-Microscale_LoRa_Modem-if00").symlink_to("../../ttyACM0")
    assert boot(pi) == 0
    assert any(c.startswith("hubctl setup") for c in calls(pi))


def test_rescan_before_first_start_leaves_it_to_boot(pi):
    (pi["by_id"] / "usb-x").symlink_to("../../ttyUSB0")
    assert rescan(pi) == 0 and calls(pi) == []


def test_failed_rescan_is_tried_on_the_next_event(pi):
    put_factory(pi)
    boot(pi)
    (pi["by_id"] / "usb-x").symlink_to("../../ttyUSB0")
    (pi["tmp"] / "FAIL_SETUP").write_text("")
    assert rescan(pi) == 1
    assert state(pi)["ports"] == []                # not recorded: the next event tries again
    (pi["tmp"] / "FAIL_SETUP").unlink()
    assert rescan(pi) == 0 and state(pi)["ports"] == ["usb-x"]


# ── hostname rule ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("serial,name", [
    ("hub-a2b3c4", "hub-a2b3c4"),
    ("HUB_Bench_01", "hub-bench-01"),
    ("site7", "hub-site7"),
    ("hub-" + "x" * 80, "hub-" + "x" * 59),
])
def test_hostname_for(serial, name):
    assert firstboot.hostname_for(serial) == name


def test_hostname_for_rejects_nothing_usable():
    with pytest.raises(firstboot.HubError):
        firstboot.hostname_for("___")


# ── hubctl's build switch, with the real hubctl and a stub docker ────────────


def test_hubctl_skips_the_build_only_when_asked_and_the_image_is_there(tmp_path):
    deploy = tmp_path / "deploy" / "hub"
    (deploy / "config").mkdir(parents=True)
    shutil.copy(ROOT / "deploy" / "hub" / "hubctl", deploy / "hubctl")
    (deploy / "config" / "hub.yaml").write_text("hub: {}\n")
    (deploy / "config" / "factory.json").write_text("{}")
    log = tmp_path / "docker.log"
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "docker").write_text(f'#!/bin/sh\necho "docker $*" >> "{log}"\n'
                                 f'[ "$1 $2" = "image inspect" ] && [ ! -e "{tmp_path}/HAVE_IMAGE" ] && exit 1\nexit 0\n')
    (bin_ / "docker").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}"}

    def run(**extra):
        log.unlink(missing_ok=True)
        subprocess.run([str(deploy / "hubctl"), "setup"], env={**env, **extra}, check=True,
                       capture_output=True)
        return log.read_text()

    assert "docker compose build -q" in run()                           # by hand: always builds
    assert "docker compose build -q" in run(HUBCTL_NO_BUILD="1")        # no image yet: builds
    (tmp_path / "HAVE_IMAGE").write_text("")
    got = run(HUBCTL_NO_BUILD="1")
    assert "docker compose build" not in got and "docker compose up -d --remove-orphans" in got


# ── stock_hub --boot-dir ─────────────────────────────────────────────────────


def _fake_api(calls_seen):
    def http(method, url, body, headers):
        calls_seen.append((method, url, body))
        return 201, {"serial": "hub-a2b3c4", "secret": SECRET, "code": "abcd-efgh-jkmn"}
    return http


def test_stock_writes_factory_on_the_boot_partition(tmp_path):
    boot_dir = tmp_path / "bootfs"
    boot_dir.mkdir()
    for f in ("config.txt", "cmdline.txt", "microscale-hub.txt"):
        (boot_dir / f).write_text("")
    seen = []
    got = stock_hub.stock("https://api.test/api", "tok", None, note="bench", http=_fake_api(seen), boot_dir=boot_dir)
    assert got["factory_file"] == str(boot_dir / "factory.json")
    assert json.loads((boot_dir / "factory.json").read_text()) == {"serial": "hub-a2b3c4", "secret": SECRET}
    assert seen[0][:2] == ("POST", "https://api.test/api/hubs/stock")
    with pytest.raises(SystemExit, match="already belongs"):
        stock_hub.stock("https://api.test/api", "tok", None, http=_fake_api(seen), boot_dir=boot_dir)
    assert len(seen) == 1                          # refused before the API made a second hub


@pytest.mark.parametrize("files,why", [
    ((), "not a Raspberry Pi boot partition"),
    (("config.txt", "cmdline.txt"), "not written with the Microscale hub image"),
])
def test_stock_refuses_a_folder_that_is_not_a_hub_card(tmp_path, files, why):
    for f in files:
        (tmp_path / f).write_text("")
    seen = []
    with pytest.raises(SystemExit, match=why):
        stock_hub.stock("https://api.test/api", "tok", None, http=_fake_api(seen), boot_dir=tmp_path)
    assert seen == []


def test_stock_cli_boot_dir_prints_only_the_label(tmp_path, monkeypatch, capsys):
    boot_dir = tmp_path / "bootfs"
    boot_dir.mkdir()
    for f in ("config.txt", "cmdline.txt", "microscale-hub.txt"):
        (boot_dir / f).write_text("")
    monkeypatch.setenv("PROVISION_TOKEN", "tok")
    real = stock_hub.stock
    monkeypatch.setattr(stock_hub, "stock", lambda *a, **k: real(*a, http=_fake_api([]), **k))
    monkeypatch.setattr(sys, "argv", ["stock_hub.py", "--boot-dir", str(boot_dir)])
    stock_hub.main()
    out = capsys.readouterr().out
    assert "hub-a2b3c4" in out and "abcd-efgh-jkmn" in out and SECRET not in out


# ── the image's files ────────────────────────────────────────────────────────


def test_units_and_udev_rule_fit_together():
    files = IMAGE / "files"
    main = (files / "microscale-hub.service").read_text()
    assert "ExecStart=/usr/bin/python3 -m hub.firstboot boot" in main
    assert "WorkingDirectory=/opt/microscale-hub" in main
    assert "Restart=on-failure" in main and "StartLimitIntervalSec=0" in main
    assert "After=network-online.target docker.service" in main
    assert "-m hub.firstboot rescan" in (files / "microscale-hub-rescan.service").read_text()
    rule = (files / "99-microscale-hub-radios.rules").read_text()
    assert 'ACTION=="add|remove"' in rule and "start microscale-hub-rescan.service" in rule and "--no-block" in rule
    status = (files / "microscale-hub-status.service").read_text()
    assert "/var/lib/microscale-hub/status" in status and "[Install]" not in status   # never enabled
    build = (IMAGE / "build.sh").read_text()
    assert "systemctl enable docker.service containerd.service microscale-hub.service microscale-hub-rescan.timer" in build
    assert "systemctl disable ssh.service" in build


def test_build_check_passes():
    got = subprocess.run(["bash", str(IMAGE / "build.sh"), "--check"], capture_output=True, text=True)
    assert got.returncode == 0, got.stderr


@pytest.mark.skipif(not shutil.which("shellcheck"), reason="shellcheck not installed")
def test_shellcheck():
    subprocess.run(["shellcheck", "-x", str(IMAGE / "build.sh"), str(ROOT / "deploy" / "hub" / "hubctl")],
                   check=True, cwd=IMAGE)
