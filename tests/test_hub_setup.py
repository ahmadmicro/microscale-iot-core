"""The hub bundle (deploy/hub, docs/hub.md): radio detection, the configs setup writes, the hub
broker's passwords and ACL (against a real mosquitto), and the scheduler."""
import json
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

import paho.mqtt.client as mqtt
import pytest
import yaml

from conftest import ROOT, wait_for

sys.path.insert(0, str(ROOT))

from hub import scheduler, setup  # noqa: E402
from test_cloud_link import MOSQUITTO, Mosquitto, _free_port  # noqa: E402

# ── radio detection ──────────────────────────────────────────────────────────


def test_hdlc_crc_is_x25():
    assert setup._crc16_x25(b"123456789") == 0x906E           # the CRC-16/X-25 check value
    frame = setup.SPINEL_NCP_VERSION
    assert frame[0] == frame[-1] == 0x7E and frame[1:4] == b"\x81\x02\x02"


class Ports:
    """What answers on each port, by what was sent to it."""

    def __init__(self, answers: dict[str, dict[bytes, bytes]]):
        self.answers, self.asked = answers, []

    def __call__(self, port, baud, send):
        self.asked.append((port, send))
        if port == "/dev/gone":
            raise OSError("no such device")
        return self.answers.get(port, {}).get(send, b"")


LORA = {setup.LORA_HELLO: b'boot...\n{"modem":"microscale-lora","v":1}\n'}
RCP = {setup.SPINEL_NCP_VERSION: b"\x7e\x81\x06\x02OPENTHREAD/1.4.0; ESP32H2\x00\x12\x34\x7e"}
EMBER = {setup.ASH_RESET: b"\x1a\xc1\x02\x0b\x0a\x52\x7e"}
ZSTACK = {b"\xef" + setup.ZNP_PING: b"\xfe\x02\x61\x01\x59\x06\x3d"}


def test_detect_finds_each_radio_by_its_answer():
    ports = Ports({"/dev/a": EMBER, "/dev/b": RCP, "/dev/c": LORA, "/dev/d": {}, "/dev/e": ZSTACK})
    got = setup.detect(["/dev/a", "/dev/b", "/dev/c", "/dev/d", "/dev/e", "/dev/gone"], {}, ports)
    assert got == {"zigbee": {"port": "/dev/a", "adapter": "ember"},
                   "thread": {"port": "/dev/b", "adapter": None},
                   "lora": {"port": "/dev/c", "adapter": None}}      # the second Zigbee stick is not used
    assert setup.probe("/dev/e", ports) == ("zigbee", "zstack")


def test_named_and_skipped_ports_are_not_probed():
    ports = Ports({"/dev/a": EMBER, "/dev/rs485": EMBER})
    cfg = {"ports": {"zigbee": "/dev/a", "zigbee_adapter": "ember"}, "skip_ports": ["/dev/rs485"]}
    got = setup.detect(["/dev/a", "/dev/rs485"], cfg, ports)
    assert got == {"zigbee": {"port": "/dev/a", "adapter": "ember"}}
    assert ports.asked == []


# ── what setup writes ────────────────────────────────────────────────────────


@pytest.fixture
def deploy(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "hub.yaml").write_text(yaml.safe_dump({
        "hub": {"api": "https://iot.microscale.net/api", "key_file": "/config/hub.key"},
        "lora": {"band": 433}, "interface": "wlan0",
        "wifi": {"ssid": "Shop", "password_file": "/config/wifi.psk"},
        "schedules": [{"name": "Lights on", "at": "18:30", "device": "zb-a1b2c3", "value": "on"}],
        "hem": {"site_file": "/config/hem/site.yaml"},
    }))
    return tmp_path


def test_setup_writes_every_config(deploy):
    ports = Ports({"/dev/zb": EMBER, "/dev/rcp": RCP, "/dev/lora": LORA})
    got = setup.setup(deploy, ports=["/dev/zb", "/dev/rcp", "/dev/lora"], talk=ports)
    conf = deploy / "config"
    env = dict(line.split("=", 1) for line in (deploy / ".env").read_text().splitlines()
               if line and not line.startswith("#"))
    assert env["COMPOSE_PROFILES"] == "lora,thread,zigbee,hem"
    assert env["ZIGBEE_PORT"] == "/dev/zb" and env["THREAD_PORT"] == "/dev/rcp" and env["LORA_PORT"] == "/dev/lora"
    assert env["HUB_IFACE"] == "wlan0" and env["HEM_ARGS"] == "--dry-run"

    link = yaml.safe_load((conf / "run" / "link.yaml").read_text())
    assert link["radios"] == ["lora", "thread", "zigbee"]
    assert link["schedules"][0]["name"] == "Lights on"
    for name in ("zigbee2mqtt_bridge", "matter_controller_bridge", "lora_bridge"):
        b = yaml.safe_load((conf / "run" / f"{name}.yaml").read_text())
        assert b["hub"] == {"api": setup.LOCAL_API, "key_file": "/config/secrets/local.key"}, name
        assert b["broker"] == {"url": setup.LOCAL_BROKER}, name
    assert yaml.safe_load((conf / "run" / "lora_bridge.yaml").read_text())["radio"]["band"] == 433
    assert yaml.safe_load((conf / "run" / "matter_controller_bridge.yaml").read_text())["wifi"]["ssid"] == "Shop"

    z2m = yaml.safe_load((conf / "z2m" / "configuration.yaml").read_text())
    assert z2m["serial"] == {"port": "/dev/zigbee", "adapter": "ember"}
    assert z2m["mqtt"]["password"] == (conf / "secrets" / "hub.pw").read_text().strip()

    # run again: the secrets stay, and Zigbee2MQTT's own settings (its network key) are kept
    z2m["advanced"]["network_key"] = [1, 2, 3]
    (conf / "z2m" / "configuration.yaml").write_text(yaml.safe_dump(z2m))
    again = setup.setup(deploy, ports=["/dev/zb"], talk=ports)
    assert again["lan_code"] == got["lan_code"]
    z2m2 = yaml.safe_load((conf / "z2m" / "configuration.yaml").read_text())
    assert z2m2["advanced"]["network_key"] == [1, 2, 3]
    assert (conf / "secrets" / "local.key").stat().st_mode & 0o077 == 0


@pytest.mark.skipif(not MOSQUITTO, reason="no mosquitto binary")
def test_hub_broker_passwords_and_acl(deploy):
    got = setup.setup(deploy, ports=[], talk=Ports({}))
    conf = deploy / "config"
    port = _free_port()
    broker = Mosquitto(deploy, port, extra=(
        f"allow_anonymous false\npassword_file {conf / 'mosquitto' / 'passwd'}\n"
        f"acl_file {conf / 'mosquitto' / 'acl'}\n")).start()
    try:
        hub_pw = (conf / "secrets" / "hub.pw").read_text().strip()

        def connect(user, pw):
            c = mqtt.Client(client_id=f"{user}-{uuid.uuid4().hex[:6]}")
            c.username_pw_set(user, pw)
            rc = []
            c.on_connect = lambda cl, u, f, r: rc.append(r)
            c.connect("127.0.0.1", port)
            c.loop_start()
            wait_for(lambda: rc, 5)
            return c, rc[0] if rc else None

        hub, rc = connect("hub", hub_pw)
        assert rc == 0
        seen = []
        hub.on_message = lambda cl, u, m: seen.append(m.topic)
        hub.subscribe("ms/#", qos=1)
        time.sleep(0.3)
        dash, rc = connect("dashboard", got["lan_code"])
        assert rc == 0
        dash.publish("ms/s/zb-1/main/device.relay/cmd", "true", qos=1)       # allowed
        dash.publish("ms/s/zb-1/main/device.relay", '{"v": true}', qos=1)    # a reading: refused
        assert wait_for(lambda: "ms/s/zb-1/main/device.relay/cmd" in seen, 5)
        time.sleep(0.5)
        assert "ms/s/zb-1/main/device.relay" not in seen
        _, rc = connect("dashboard", "wrong-code")
        assert rc == 5                                                       # not authorised
        for c in (hub, dash):
            c.loop_stop()
            c.disconnect()
    finally:
        broker.stop()


# ── the scheduler ────────────────────────────────────────────────────────────

LAGOS = timezone(timedelta(hours=1))


def test_schedules_are_checked_before_they_run():
    with pytest.raises(ValueError, match="HH:MM"):
        scheduler.parse([{"at": "25:00", "device": "d", "value": "on"}])
    with pytest.raises(ValueError, match="unknown days"):
        scheduler.parse([{"at": "18:00", "days": ["funday"], "device": "d", "value": "on"}])
    with pytest.raises(ValueError, match="accepts"):
        scheduler.parse([{"at": "18:00", "device": "d", "value": True}])
    with pytest.raises(ValueError, match="no device"):
        scheduler.parse([{"at": "18:00", "value": "on"}])


def test_scheduler_fires_once_and_never_late():
    s = scheduler.Scheduler({"site": "shop", "schedules": [
        {"name": "Lights on", "at": "18:30", "device": "zb-a1b2c3", "value": "on", "priority": 40},
        {"name": "Weekend pump", "at": "06:00", "days": ["sat", "sun"], "device": "zb-0000aa",
         "value": "off"}]})
    sat = datetime(2026, 12, 19, 18, 29, 50, tzinfo=LAGOS)                  # a Saturday
    assert s.commands(sat) == []
    got = s.commands(sat + timedelta(seconds=15))
    assert len(got) == 1
    topic, cmd = got[0]
    assert topic == "ms/shop/zb-a1b2c3/main/device.relay/cmd"
    assert cmd == {"v": "on", "id": "sched-lights-on-20261219T1830", "by": "schedule", "prio": 40,
                   "reason": "Lights on"}
    assert s.commands(sat + timedelta(seconds=30)) == []                    # once
    # the hub was off at 06:00 on Sunday and came back at 06:05: not made up
    s2 = scheduler.Scheduler({"site": "shop", "schedules": [
        {"name": "Weekend pump", "at": "06:00", "days": ["sat", "sun"], "device": "zb-0000aa", "value": "off"}]})
    assert s2.commands(datetime(2026, 12, 20, 6, 5, tzinfo=LAGOS)) == []
    # back at 06:00:40 (a fresh start): still within the grace, so it runs
    s2 = scheduler.Scheduler({"site": "shop", "schedules": [
        {"name": "Weekend pump", "at": "06:00", "days": ["sat", "sun"], "device": "zb-0000aa", "value": "off"}]})
    assert len(s2.commands(datetime(2026, 12, 20, 6, 0, 40, tzinfo=LAGOS))) == 1
    # a weekday does not run the weekend one
    s3 = scheduler.Scheduler({"site": "shop", "schedules": [
        {"name": "Weekend pump", "at": "06:00", "days": ["sat", "sun"], "device": "zb-0000aa", "value": "off"}]})
    s3.commands(datetime(2026, 12, 21, 5, 59, tzinfo=LAGOS))
    assert s3.commands(datetime(2026, 12, 21, 6, 0, 30, tzinfo=LAGOS)) == []


def test_compose_bundle_is_valid():
    """docker compose accepts the bundle with every profile on (skips without docker)."""
    import shutil
    if not shutil.which("docker"):
        pytest.skip("no docker")
    hub = ROOT / "deploy" / "hub"
    r = subprocess.run(["docker", "compose", "--profile", "zigbee", "--profile", "thread", "--profile", "lora",
                        "--profile", "lorawan", "--profile", "lorawan-cloud",
                        "--profile", "hem", "--profile", "setup", "config", "--quiet"],
                       cwd=hub, capture_output=True, text=True, env={"PATH": "/usr/local/bin:/usr/bin:/bin",
                                                                      "HOME": str(ROOT)})
    if "Cannot connect" in r.stderr or "not found" in r.stderr:
        pytest.skip(r.stderr.strip())
    assert r.returncode == 0, r.stderr
