"""Hub setup (docs/hub.md): find the radios, make the hub's own secrets, write every program's config.

The same image runs on every hub variant; this decides what a given box runs. It looks at
each USB serial port and asks what is on the other end, in the radio's own protocol:

    LoRa modem       our Modem firmware answers {"hello":1} with {"modem":"microscale-lora"}
    Thread RCP       an OpenThread RCP (ESP32-H2 ot_rcp) answers a Spinel version query
    Zigbee (EmberZNet, e.g. ZB-GW04 v1.2, Sonoff Dongle-E)    answers an ASH reset
    Zigbee (Z-Stack, e.g. Sonoff Dongle-P, CC2652)            answers a ZNP SYS_PING

A port named in hub.yaml under `ports:` is taken as given and not probed; `skip_ports:` are
left alone (an RS-485 adapter on a Modbus line, say).

    python -m hub.setup --deploy-dir /deploy          # in the setup container: ./hubctl setup

It writes, under <deploy-dir>:
    .env                          COMPOSE_PROFILES and the radio device paths
    config/run/link.yaml          the cloud link and the scheduler
    config/run/zigbee2mqtt_bridge.yaml, matter_controller_bridge.yaml, lora_bridge.yaml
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
    ]
    if cfg.get("hem"):
        lines.append(f"HEM_SITE={cfg['hem'].get('site_file', '/config/hem/site.yaml')}")
        lines.append(f"HEM_ARGS={'' if cfg['hem'].get('live') else '--dry-run'}")
    env = deploy / ".env"
    env.write_text("\n".join(lines) + "\n")
    return env


def setup(deploy: Path, *, ports: list[str] | None = None,
          talk: Callable[[str, int, bytes], bytes] = _talk) -> dict:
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

    radios = detect(serial_ports() if ports is None else ports, cfg, talk)
    files = write_configs(deploy, cfg, radios)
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
