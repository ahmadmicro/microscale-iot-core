"""Hub setup (docs/hub.md): find the radios, make the hub's own secrets, write every program's config.

The same image runs on every hub variant; this decides what a given box runs. It looks at
each USB serial port and asks what is on the other end, in the radio's own protocol:

    LoRa modem       our Modem firmware answers {"hello":1} with {"modem":"microscale-lora"}
    Thread RCP       an OpenThread RCP (ESP32-H2 ot_rcp) answers a Spinel version query
    Zigbee (EmberZNet, e.g. ZB-GW04 v1.2, Sonoff Dongle-E)    answers an ASH reset
    Zigbee (Z-Stack, e.g. Sonoff Dongle-P, CC2652)            answers a ZNP SYS_PING

A port named in hub.yaml under `ports:` is taken as given and not probed; `skip_ports:` are
left alone (an RS-485 adapter on a Modbus line, say).

A LoRaWAN concentrator (SX1302) is not probed: it is declared in hub.yaml under `lorawan:`
(detect_lorawan below says why, and what setup can find on its own).

    python -m hub.setup --deploy-dir /deploy          # in the setup container: ./hubctl setup

It writes, under <deploy-dir>:
    .env                          COMPOSE_PROFILES and the radio device paths
    config/run/link.yaml          the cloud link and the scheduler
    config/run/zigbee2mqtt_bridge.yaml, matter_controller_bridge.yaml, lora_bridge.yaml,
                                  chirpstack_bridge.yaml
    config/secrets/lorawan.env    ChirpStack's secrets (a `lorawan:` section in hub.yaml)
    config/z2m/configuration.yaml Zigbee2MQTT (only its mqtt and serial sections are kept up to date)
    config/mosquitto/passwd, acl  the hub's broker: user `hub` (programs), `dashboard` (LAN code)
    config/secrets/               local.key, hub.pw, lan.code: made once, never printed but the code
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import socket
import sys
import time
from pathlib import Path
from typing import Callable

import yaml

# ── secrets ──────────────────────────────────────────────────────────────────

CODE_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"     # no 0/o, 1/l/i: it is read off a screen


def lan_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(12))
    return "-".join(raw[i:i + 4] for i in range(0, 12, 4))


def mosquitto_hash(password: str, iterations: int = 20000) -> str:
    """mosquitto_passwd's format ($7$: PBKDF2-SHA512, 64-byte salt), so no extra tool is needed."""
    salt = os.urandom(64)
    dk = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, iterations)
    return f"$7${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def _secret(path: Path, make: Callable[[], str]) -> str:
    if path.exists() and path.read_text().strip():
        return path.read_text().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    value = make()
    path.write_text(value + "\n")
    path.chmod(0o600)
    return value


MOSQUITTO_ACL = """# written by hub.setup: programs on the hub are `hub`; the LAN dashboard is `dashboard`
user hub
topic readwrite #

user dashboard
topic read ms/#
topic write ms/+/+/+/+/cmd
"""

# ── probing ──────────────────────────────────────────────────────────────────

LORA_HELLO = b'{"hello":1}\n'
ASH_RESET = b"\x1a\xc0\x38\xbc\x7e"          # cancel, RST frame (+CRC), flag
ZNP_PING = b"\xfe\x00\x21\x01\x20"            # SOF, len 0, SYS_PING, FCS


def _crc16_x25(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


def hdlc_frame(payload: bytes) -> bytes:
    fcs = _crc16_x25(payload)
    raw = payload + bytes([fcs & 0xFF, fcs >> 8])
    out = bytearray(b"\x7e")
    for b in raw:
        if b in (0x7E, 0x7D, 0x11, 0x13, 0xF8):
            out += bytes([0x7D, b ^ 0x20])
        else:
            out.append(b)
    out.append(0x7E)
    return bytes(out)


SPINEL_NCP_VERSION = hdlc_frame(bytes([0x81, 0x02, 0x02]))   # header, PROP_VALUE_GET, NCP_VERSION

# (radio, adapter, baud, what to send, how to recognise the answer)
PROBES: list[tuple[str, str | None, int, bytes, Callable[[bytes], bool]]] = [
    ("lora", None, 115200, LORA_HELLO, lambda r: b'"microscale-lora"' in r),
    ("thread", None, 460800, SPINEL_NCP_VERSION, lambda r: b"OPENTHREAD" in r.upper()),
    ("zigbee", "ember", 115200, ASH_RESET, lambda r: b"\xc1\x02" in r),
    ("zigbee", "zstack", 115200, b"\xef" + ZNP_PING, lambda r: b"\xfe\x02\x61\x01" in r),
]


def _talk(port: str, baud: int, send: bytes, wait: float = 1.5) -> bytes:
    import serial  # pyserial: in the hub image
    with serial.Serial(port, baud, timeout=0.1) as s:
        s.reset_input_buffer()
        s.write(send)
        got, end = b"", time.time() + wait
        while time.time() < end:
            got += s.read(256)
        return got


def probe(port: str, talk: Callable[[str, int, bytes], bytes] = _talk) -> tuple[str, str | None] | None:
    for radio, adapter, baud, send, ok in PROBES:
        try:
            if ok(talk(port, baud, send)):
                return radio, adapter
        except OSError:
            return None
    return None


def detect(ports: list[str], cfg: dict, talk: Callable[[str, int, bytes], bytes] = _talk) -> dict[str, dict]:
    """radio -> {port, adapter}. Ports named in the config win; the first of each radio is used."""
    found: dict[str, dict] = {}
    given = cfg.get("ports") or {}
    for radio in ("zigbee", "thread", "lora"):
        if given.get(radio):
            found[radio] = {"port": given[radio], "adapter": given.get(f"{radio}_adapter")}
    skip = set(cfg.get("skip_ports") or []) | {f["port"] for f in found.values()}
    for port in ports:
        if port in skip:
            continue
        hit = probe(port, talk)
        if hit and hit[0] not in found:
            found[hit[0]] = {"port": port, "adapter": hit[1]}
        elif hit:
            print(f"setup: a second {hit[0]} radio on {port} is not used")
    return found


def serial_ports(by_id: Path = Path("/dev/serial/by-id")) -> list[str]:
    try:
        return sorted(str(p) for p in by_id.iterdir())
    except OSError:
        return []

# ── LoRaWAN concentrator (docs/lorawan.md) ───────────────────────────────────
#
# An SX1302 concentrator cannot be asked what it is the way the radios above can:
#   * on SPI (a Pi HAT: RAK2287/RAK5146 on their Pi HAT, Seeed WM1302 SPI) it sits behind
#     /dev/spidev0.0, which exists on every Pi with SPI on; telling a concentrator from anything
#     else there means resetting the chip through a GPIO and reading its version register, which
#     setup must not do to a board it does not know. So an SPI concentrator is DECLARED.
#   * on USB (RAK5146 USB, RAK2287 USB, Seeed WM1302 USB: the Semtech CoreCell USB design) an
#     STM32 bridges USB to the SX1302 and shows up as an ST "Virtual COM Port" (USB 0483:5740).
#     Many other STM32 boards use the same id, so setup only uses the first such port when
#     hub.yaml asks for a USB concentrator without naming its port, and otherwise only says it
#     saw one.
#
#   lorawan:
#     concentrator: spi            # or usb
#     port: /dev/spidev0.0         # spi: the SPI device; usb: a /dev/serial/by-id path (found if left out)
#     reset_gpio: 17               # spi: the HAT's SX1302 reset pin (17 on RAK and Seeed HATs)
#     power_gpio: 0                # spi: a power-enable pin, if the HAT has one (0 = none)
#     gateway_eui: ""              # read from the chip when empty
#     chirpstack: hub              # hub: ChirpStack on this hub; cloud: one ChirpStack on our VM
#     cloud: { mqtt: wss://lorawan.microscale.net/mqtt, application: "<id>" }   # chirpstack: cloud
#     devices: { <DevEUI>: { name: Roof tank, profile: dragino.ldds75, tank: { empty_m: 2.5, full_m: 0.5 } } }

ST_VCP = ("0483", "5740")          # STMicroelectronics Virtual COM Port: the CoreCell USB MCU


def usb_id(port: str) -> tuple[str, str] | None:
    """(vendor, product) of a USB serial port, from sysfs; None when it is not USB."""
    try:
        tty = Path(os.path.realpath(port)).name
        dev = Path(os.path.realpath(f"/sys/class/tty/{tty}/device"))
        for d in (dev, *dev.parents):
            if (d / "idVendor").exists():
                return (d / "idVendor").read_text().strip(), (d / "idProduct").read_text().strip()
    except OSError:
        pass
    return None


def detect_lorawan(cfg: dict, ports: list[str],
                   ids: Callable[[str], tuple[str, str] | None] = usb_id) -> dict[str, dict]:
    """{"lorawan": {...}} when hub.yaml declares a concentrator (and its USB port is found)."""
    lw = cfg.get("lorawan")
    candidates = [p for p in ports if ids(p) == ST_VCP]
    if not lw:
        for p in candidates:
            print(f"setup: {p} may be a LoRaWAN concentrator (USB CoreCell); add `lorawan:` to hub.yaml to use it")
        return {}
    kind = str(lw.get("concentrator", "spi")).lower()
    if kind not in ("spi", "usb"):
        raise SystemExit("hub.yaml lorawan.concentrator must be spi or usb")
    port = lw.get("port") or ("/dev/spidev0.0" if kind == "spi" else (candidates[0] if candidates else None))
    if not port:
        print("setup: hub.yaml asks for a USB LoRaWAN concentrator and none was found (USB 0483:5740)")
        return {}
    mode = str(lw.get("chirpstack", "hub")).lower()
    if mode not in ("hub", "cloud"):
        raise SystemExit("hub.yaml lorawan.chirpstack must be hub or cloud")
    return {"lorawan": {"port": port, "adapter": kind, "chirpstack": mode,
                        "reset_gpio": int(lw.get("reset_gpio", 17)), "power_gpio": int(lw.get("power_gpio", 0)),
                        "gateway_eui": str(lw.get("gateway_eui") or ""), "cloud": lw.get("cloud") or {},
                        "devices": lw.get("devices") or {}}}


def write_lorawan(deploy: Path, radios: dict[str, dict], hub_pw: str) -> dict[str, Path]:
    """The ChirpStack bridge's config and ChirpStack's secrets (config/secrets/lorawan.env, which
    compose hands to ChirpStack, its gateway bridge and its Postgres)."""
    lw = radios.get("lorawan")
    if not lw:
        return {}
    conf = deploy / "config"
    out: dict[str, Path] = {}
    sec = conf / "secrets"
    api_secret = _secret(sec / "chirpstack.secret", lambda: secrets.token_urlsafe(32))
    pg_pw = _secret(sec / "chirpstack.pg", lambda: secrets.token_urlsafe(24))
    cloud = lw.get("cloud") or {}
    if lw["chirpstack"] == "cloud":
        # the gateway bridge logs in to the cloud ChirpStack's broker with the site's own account
        gw_user = str(cloud.get("username", ""))
        gw_pw = (sec / "chirpstack-cloud.pw").read_text().strip() if (sec / "chirpstack-cloud.pw").exists() else ""
        if not gw_pw:
            print("setup: put the cloud ChirpStack broker password in config/secrets/chirpstack-cloud.pw")
    else:
        gw_user, gw_pw = "hub", hub_pw
    env = sec / "lorawan.env"
    if env.exists():
        env.chmod(0o600)
    fd = os.open(env, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)    # never readable by others
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join([
            "# written by hub.setup: ChirpStack's secrets on this hub (never printed)",
            "MQTT_USERNAME=hub", f"MQTT_PASSWORD={hub_pw}",
            f"CHIRPSTACK_API_SECRET={api_secret}",
            f"POSTGRES_PASSWORD={pg_pw}", f"CHIRPSTACK_PG_PASSWORD={pg_pw}",
            f"INTEGRATION__MQTT__AUTH__GENERIC__USERNAME={gw_user}",
            f"INTEGRATION__MQTT__AUTH__GENERIC__PASSWORD={gw_pw}",
        ]) + "\n")
    out["lorawan_env"] = env
    bridge: dict = {"hub": _bridge_hub(), "broker": {"url": LOCAL_BROKER},
                    "chirpstack": {"topic_prefix": "application", "applications": ["+"],
                                   "api": {"url": "http://127.0.0.1:8090",
                                           "token_file": "/config/secrets/chirpstack.token"}},
                    "state_file": "/data/lorawan-state.json", "devices": lw.get("devices") or {}}
    if lw["chirpstack"] == "cloud":
        # one ChirpStack on our VM: the hub reads its own application's events there
        bridge["chirpstack"] = {"mqtt": {"url": cloud.get("mqtt", "wss://lorawan.microscale.net/mqtt"),
                                         "username": cloud.get("username", ""),
                                         "password_file": "/config/secrets/chirpstack-cloud.pw"},
                                "topic_prefix": "application",
                                "applications": [str(cloud.get("application", "+"))]}
    out["lorawan"] = conf / "run" / "chirpstack_bridge.yaml"
    out["lorawan"].write_text(yaml.safe_dump(bridge, sort_keys=False))
    return out


def lorawan_env_lines(radios: dict[str, dict]) -> list[str]:
    lw = radios.get("lorawan") or {}
    return [f"LORAWAN_COM_TYPE={lw.get('adapter', 'spi').upper()}",
            f"LORAWAN_PORT={lw.get('port', '/dev/null')}",
            f"LORAWAN_RESET_GPIO={lw.get('reset_gpio', 17)}",
            f"LORAWAN_POWER_GPIO={lw.get('power_gpio', 0)}",
            f"GATEWAY_EUI={lw.get('gateway_eui', '')}",
            # where the gateway bridge sends the gateway's frames: this hub's broker, or the cloud's
            "LORAWAN_GW_MQTT=" + (str((lw.get("cloud") or {}).get("gateway_mqtt", "wss://lorawan.microscale.net/mqtt"))
                                  if lw.get("chirpstack") == "cloud" else "tcp://127.0.0.1:1883")]


# ── configs ──────────────────────────────────────────────────────────────────

LOCAL_API = "http://127.0.0.1:8091"
LOCAL_BROKER = "mqtt://127.0.0.1:1883"


def _bridge_hub() -> dict:
    return {"api": LOCAL_API, "key_file": "/config/secrets/local.key"}


def write_configs(deploy: Path, cfg: dict, radios: dict[str, dict]) -> dict[str, Path]:
    conf = deploy / "config"
    run = conf / "run"
    run.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}

    hub = cfg.get("hub") or {}
    link = {
        "hub": {"api": hub.get("api", "https://iot.microscale.net/api"),
                "key_file": hub.get("key_file", "/config/hub.key"),
                # a hub from stock: its key is collected into key_file once it is claimed
                "factory_file": hub.get("factory_file", "/config/factory.json")},
        "cloud_broker": cfg.get("cloud_broker") or {"url": "wss://iot.microscale.net/mqtt"},
        "local_broker": {"url": LOCAL_BROKER, "username": "hub", "password_file": "/config/secrets/hub.pw"},
        "local_api": {"listen": "127.0.0.1:8091", "key_file": "/config/secrets/local.key"},
        "state_dir": "/data",
        "radios": sorted(radios),
        "dashboard": {"out": "/data/site/dashboard.json", "broker": "/mqtt"},
        # the cloud link tells the cloud where the LAN dashboard is, so Forge can link to it
        "lan": {"host": (os.environ.get("HUB_HOSTNAME") or socket.gethostname()) + ".local",
                "code_file": "/config/secrets/lan.code"},
        "schedules": cfg.get("schedules") or [],
    }
    out["link"] = run / "link.yaml"
    out["link"].write_text(yaml.safe_dump(link, sort_keys=False))

    if "zigbee" in radios:
        out["zigbee"] = run / "zigbee2mqtt_bridge.yaml"
        out["zigbee"].write_text(yaml.safe_dump({
            "hub": _bridge_hub(), "broker": {"url": LOCAL_BROKER}, "z2m_base": "zigbee2mqtt",
            "devices": (cfg.get("zigbee") or {}).get("devices") or {}}, sort_keys=False))
        z2m = conf / "z2m" / "configuration.yaml"
        z2m.parent.mkdir(parents=True, exist_ok=True)
        current = (yaml.safe_load(z2m.read_text()) or {}) if z2m.exists() else {
            "homeassistant": {"enabled": False}, "frontend": {"enabled": False},
            "availability": {"enabled": True},
            "advanced": {"log_level": "info", "network_key": "GENERATE", "pan_id": "GENERATE",
                         "ext_pan_id": "GENERATE"}, "version": 4}
        pw = (conf / "secrets" / "hub.pw").read_text().strip()
        current["mqtt"] = {"server": LOCAL_BROKER, "user": "hub", "password": pw, "base_topic": "zigbee2mqtt"}
        serial = {"port": "/dev/zigbee"}
        if radios["zigbee"].get("adapter"):
            serial["adapter"] = radios["zigbee"]["adapter"]
        current["serial"] = serial
        z2m.write_text(yaml.safe_dump(current, sort_keys=False))
        z2m.chmod(0o600)
        out["z2m"] = z2m

    if "thread" in radios:
        matter = {"hub": _bridge_hub(), "broker": {"url": LOCAL_BROKER},
                  "matter_server": "ws://127.0.0.1:5580/ws",
                  "thread": {"otbr": "http://127.0.0.1:8081"},
                  "names_file": "/data/matter-names.json"}
        if cfg.get("wifi"):
            matter["wifi"] = cfg["wifi"]
        out["thread"] = run / "matter_controller_bridge.yaml"
        out["thread"].write_text(yaml.safe_dump(matter, sort_keys=False))

    if "lora" in radios:
        lora = cfg.get("lora") or {}
        out["lora"] = run / "lora_bridge.yaml"
        out["lora"].write_text(yaml.safe_dump({
            "hub": _bridge_hub(), "broker": {"url": LOCAL_BROKER},
            "radio": {"port": "/dev/lora", "band": int(lora.get("band", 868))},
            "nodes_file": "/data/lora-nodes.yaml", "state_file": "/data/lora-state.json"}, sort_keys=False))
    return out


def write_env(deploy: Path, cfg: dict, radios: dict[str, dict]) -> Path:
    profiles = sorted(radios)
    if (radios.get("lorawan") or {}).get("chirpstack") == "cloud":
        profiles[profiles.index("lorawan")] = "lorawan-cloud"     # gateway side only
    if cfg.get("hem"):
        profiles.append("hem")
    lines = [
        "# written by hub.setup: run ./hubctl setup again after plugging in a radio",
        f"COMPOSE_PROFILES={','.join(profiles)}",
        f"ZIGBEE_PORT={radios.get('zigbee', {}).get('port', '/dev/null')}",
        f"THREAD_PORT={radios.get('thread', {}).get('port', '/dev/null')}",
        f"LORA_PORT={radios.get('lora', {}).get('port', '/dev/null')}",
        f"HUB_IFACE={cfg.get('interface', 'eth0')}",
        f"TZ={cfg.get('timezone', 'Africa/Lagos')}",
        *lorawan_env_lines(radios),
    ]
    if cfg.get("hem"):
        lines.append(f"HEM_SITE={cfg['hem'].get('site_file', '/config/hem/site.yaml')}")
        lines.append(f"HEM_ARGS={'' if cfg['hem'].get('live') else '--dry-run'}")
    env = deploy / ".env"
    env.write_text("\n".join(lines) + "\n")
    return env


def setup(deploy: Path, *, ports: list[str] | None = None,
          talk: Callable[[str, int, bytes], bytes] = _talk,
          usb_ids: Callable[[str], tuple[str, str] | None] = usb_id) -> dict:
    conf = deploy / "config"
    hub_yaml = conf / "hub.yaml"
    if not hub_yaml.exists():
        raise SystemExit(f"no {hub_yaml}: copy hub.example.yaml there and put the hub key in config/hub.key")
    cfg = yaml.safe_load(hub_yaml.read_text()) or {}

    sec = conf / "secrets"
    _secret(sec / "local.key", lambda: secrets.token_urlsafe(32))
    hub_pw = _secret(sec / "hub.pw", lambda: secrets.token_urlsafe(32))
    code = _secret(sec / "lan.code", lan_code)
    mq = conf / "mosquitto"
    mq.mkdir(parents=True, exist_ok=True)
    (mq / "passwd").write_text(f"hub:{mosquitto_hash(hub_pw)}\ndashboard:{mosquitto_hash(code)}\n")
    (mq / "acl").write_text(MOSQUITTO_ACL)
    for f in ("passwd", "acl"):
        (mq / f).chmod(0o640)

    port_list = serial_ports() if ports is None else ports
    lorawan = detect_lorawan(cfg, port_list, usb_ids)
    skip = [lorawan["lorawan"]["port"]] if lorawan else []
    radios = detect(port_list, {**cfg, "skip_ports": [*(cfg.get("skip_ports") or []), *skip]}, talk)
    radios.update(lorawan)
    files = write_configs(deploy, cfg, radios)
    files.update(write_lorawan(deploy, radios, hub_pw))
    write_env(deploy, cfg, radios)
    return {"radios": radios, "files": files, "lan_code": code}


def main() -> None:
    ap = argparse.ArgumentParser(description="Microscale hub setup")
    ap.add_argument("--deploy-dir", type=Path, default=Path("/deploy"))
    args = ap.parse_args()
    got = setup(args.deploy_dir)
    radios = got["radios"]
    print("Radios found:" if radios else "No radios found: the hub runs with none (plug one in and run setup again).")
    for radio, r in sorted(radios.items()):
        print(f"  {radio:<7} {r['port']}" + (f"  ({r['adapter']})" if r.get("adapter") else ""))
    host = os.environ.get("HUB_HOSTNAME") or socket.gethostname()
    print(f"\nLAN dashboard: http://{host}.local/?token={got['lan_code']}")
    print("Keep that link to the site: it opens the dashboard on the site's own network, internet or not.")
    print(json.dumps({"radios": sorted(radios)}))


if __name__ == "__main__":
    sys.exit(main())
