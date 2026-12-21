"""The ChirpStack bridge (adapters/chirpstack_bridge.py, docs/lorawan.md) on a hub key.

The events are SYNTHETIC: written to ChirpStack v4's documented JSON event schema (the MQTT
integration with `json=true`: up, join and status events with deviceInfo, fCnt, object, rxInfo),
not captured from a live ChirpStack. The decoded `object`s follow the makers' published decoders as
we know them. The first real gateway and sensor on the bench check both (docs/lorawan.md).

Unit tests (the table, decoding, adding a device, hub setup) run everywhere. The round trips run a
fake ChirpStack on a live broker against the REAL provisioning API (as tests/test_lora_bridge.py),
and skip without a broker on localhost:1883 or Postgres binaries.
"""
import base64
import json
import stat
import sys
import time
import uuid

import pytest
import yaml

from conftest import ROOT, wait_for
from iotcore import hub as sdk_hub
from iotcore import schema

sys.path.insert(0, str(ROOT))

from adapters import chirpstack_bridge as csb  # noqa: E402
from hub import setup  # noqa: E402

TABLE = csb.load_profiles()
TENANT = "52f14cd4-c6f1-4fbd-8f87-4025e1d49242"
APP_KEY = "2b7e151628aed2a6abf7158809cf4f3c"          # a test vector, not a device's key

# ── ChirpStack v4 events, as its MQTT integration publishes them (json marshaler) ──

_clock = [0]


def _stamp() -> str:
    """A later ChirpStack timestamp each call (RFC 3339 with nanoseconds, as ChirpStack writes)."""
    _clock[0] += 1
    return f"2026-12-21T10:{_clock[0] // 60 % 60:02d}:{_clock[0] % 60:02d}.123456789Z"


def device_info(eui, app, profile_name, name="", tags=None):
    return {"tenantId": TENANT, "tenantName": "ChirpStack", "applicationId": app,
            "applicationName": "microscale", "deviceProfileId": "0b4f7f8c-0d8e-4b1e-9f5c-1d2e3f4a5b6c",
            "deviceProfileName": profile_name, "deviceName": name or eui, "devEui": eui,
            "deviceClassEnabled": "CLASS_A", "tags": tags or {}}


def up_event(eui, app, profile_name, obj, fcnt, *, rx=None, dedup=None, name="", tags=None, t=None):
    ev = {"deduplicationId": dedup or str(uuid.uuid4()), "time": t or _stamp(),
          "deviceInfo": device_info(eui, app, profile_name, name, tags),
          "devAddr": "01ab23cd", "adr": True, "dr": 5, "fCnt": fcnt, "fPort": 2, "confirmed": False,
          "data": "AQIDBA==",
          "rxInfo": rx if rx is not None else [
              {"gatewayId": "0016c001ff1a2b3c", "uplinkId": 4021, "rssi": -97, "snr": 4.5, "channel": 2,
               "location": {}, "context": "EHm0Uw==", "metadata": {"region_config_id": "eu868"},
               "crcStatus": "CRC_OK"},
              {"gatewayId": "0016c001ff4d5e6f", "uplinkId": 1188, "rssi": -88, "snr": 9.25, "channel": 2,
               "location": {}, "context": "AAkh5Q==", "crcStatus": "CRC_OK"}],
          "txInfo": {"frequency": 868500000,
                     "modulation": {"lora": {"bandwidth": 125000, "spreadingFactor": 7, "codeRate": "CR_4_5"}}}}
    if obj is not None:
        ev["object"] = obj
    return ev


def join_event(eui, app, profile_name, name=""):
    return {"deduplicationId": str(uuid.uuid4()), "time": _stamp(),
            "deviceInfo": device_info(eui, app, profile_name, name), "devAddr": "01ab23cd"}


def status_event(eui, app, profile_name, level=87.5, *, external=False, unavailable=False):
    return {"deduplicationId": str(uuid.uuid4()), "time": _stamp(),
            "deviceInfo": device_info(eui, app, profile_name), "margin": 7,
            "externalPowerSource": external, "batteryLevelUnavailable": unavailable, "batteryLevel": level}


# The makers' decoders' output, one per family
LHT65N = {"BatV": 3.068, "Bat_status": 3, "Ext_sensor": "Temperature Sensor", "Hum_SHT": "58.4",
          "TempC_DS": "327.67", "TempC_SHT": "26.71"}
EM300 = {"battery": 92, "temperature": 27.3, "humidity": 61.5}
LDDS75 = {"Bat": 3.418, "Distance": "1752 mm", "Interrupt_flag": 0, "TempC_DS18B20": "0.00", "Sensor_flag": 1}
LSE01 = {"Bat": 3.21, "TempC_DS18B20": "0.0", "water_SOIL": "25.60", "temp_SOIL": "22.30",
         "conduct_SOIL": 120, "Mod": 0, "i_flag": 0, "s_flag": 1}
LDS02 = {"BAT_V": 3.012, "DOOR_OPEN_STATUS": 1, "DOOR_OPEN_TIMES": 12, "LAST_DOOR_OPEN_DURATION": 3, "ALARM": 0, "MOD": 1}
WS301 = {"battery": 100, "magnet_status": "close", "tamper_status": "installed"}
LGT92 = {"Latitude": 6.524379, "Longitude": 3.379206, "BatV": 3.954, "ALARM_status": "FALSE", "MD": "Move",
         "LON": "ON", "FW": 164, "Roll": 1.2, "Pitch": -0.5}
LT22222 = {"ACI1_mA": 0, "ACI2_mA": 0, "AVI1_V": 0.0, "AVI2_V": 0.0, "DI1_status": "L", "DI2_status": "L",
           "DO1_status": "H", "DO2_status": "H", "RO1_status": "OFF", "RO2_status": "OFF",
           "Work_mode": "2ACI+2AVI", "Hardware_mode": "LT22222"}


# ── the table ────────────────────────────────────────────────────────────────


def test_every_row_names_canonical_metrics_and_covers_the_families():
    for key, p in TABLE.items():
        assert p.match, key
        for f in p.fields:
            assert schema.is_metric(f.metric), (key, f.path)
            if f.values:
                for v in f.values.values():
                    schema._check_commanded_value(f.metric, v)          # a value the metric holds
        for (ch, metric), w in p.writable.items():
            assert schema.is_writable(metric) and 1 <= w.fport <= 223, key
            for v in w.encode:
                schema._check_commanded_value(metric, v)
            assert (ch, metric) in {(f.channel, f.metric) for f in p.fields}, \
                f"{key}: a writable point must be reported back, or its command can never be acked"
    families = {p.family for p in TABLE.values()}
    assert {"temperature_humidity", "tank_level", "soil", "contact", "gps_tracker", "relay"} <= families


def test_a_device_profile_name_picks_its_row():
    pick = lambda n: (csb.profile_for_name(TABLE, n) or csb.Profile("none", "none")).key  # noqa: E731
    assert pick("Dragino LHT65N (EU868)") == "dragino.lht65n"
    assert pick("dragino_lht65n_v1.8") == "dragino.lht65n"
    assert pick("LHT65 EU868") == "dragino.lht65n"
    assert pick("Milesight EM300-TH") == "milesight.em300-th"
    assert pick("EM500-UDL ultrasonic") == "milesight.em500-udl"
    assert pick("Dragino LT-22222-L") == "dragino.lt22222-l"
    assert csb.profile_for_name(TABLE, "Acme Widget 3000") is None
    assert csb.profile_for_name(TABLE, None) is None


def _decoded(key, obj):
    readings, unmapped = csb.decode(TABLE[key], obj)
    return {(ch, m): v for ch, m, v in readings}, unmapped


def test_each_family_maps_to_canonical_metrics():
    got, unmapped = _decoded("dragino.lht65n", LHT65N)
    assert got == {("main", "environment.temperature"): 26.71, ("main", "environment.humidity"): 58.4}
    assert unmapped == set()                    # 327.67 = no probe: not a reading; BatV ignored

    got, _ = _decoded("milesight.em300-th", EM300)
    assert got == {("main", "environment.temperature"): 27.3, ("main", "environment.humidity"): 61.5,
                   ("main", "device.battery"): 92.0}

    got, _ = _decoded("dragino.ldds75", LDDS75)
    assert got == {("main", "level.distance"): 1.752}            # "1752 mm" -> m; probe 0.00 = none
    got, _ = _decoded("dragino.ldds75", {**LDDS75, "Distance": "No sensor"})
    assert got == {}

    got, _ = _decoded("dragino.lse01", LSE01)
    assert got == {("main", "soil.moisture"): 25.6, ("main", "soil.temperature"): 22.3,
                   ("main", "soil.conductivity"): 120.0}

    got, _ = _decoded("dragino.lds02", LDS02)
    assert got == {("main", "environment.contact"): "open"}
    got, _ = _decoded("milesight.ws301", WS301)
    assert got == {("main", "environment.contact"): "closed", ("main", "device.battery"): 100.0}

    got, _ = _decoded("dragino.lgt92", LGT92)
    assert got == {("main", "position.latitude"): 6.524379, ("main", "position.longitude"): 3.379206}
    got, _ = _decoded("dragino.lgt92", {**LGT92, "Latitude": 0, "Longitude": 0})
    assert got == {}                                              # no fix yet

    got, _ = _decoded("dragino.lt22222-l", LT22222)
    assert got == {("ro1", "device.relay"): "off", ("ro2", "device.relay"): "off"}
    for (_, metric), v in got.items():
        schema.build_envelope(metric, v)


def test_unknown_fields_are_reported_not_invented():
    got, unmapped = _decoded("milesight.em300-th", {**EM300, "co2": 612, "extra": {"pm25": 14}})
    assert set(got) == {("main", "environment.temperature"), ("main", "environment.humidity"),
                        ("main", "device.battery")}
    assert unmapped == {"co2", "extra.pm25"}
    # no row: nothing guessed from field names, everything reported
    readings, unmapped = csb.decode(None, EM300)
    assert readings == [] and unmapped == {"battery", "temperature", "humidity"}


def test_event_times_and_the_best_gateway():
    assert csb.event_ms("2026-12-21T10:15:30.123456789Z", 0) == 1797848130123
    assert csb.event_ms("2026-12-21T11:15:30.5+01:00", 0) == 1797848130500
    assert csb.event_ms("2026-12-21T10:15:30Z", 0) == 1797848130000
    assert csb.event_ms("yesterday", 5.0) == 5000
    gw = csb.best_gateway(up_event("a840414ec1b2c3d4", "x", "p", {}, 1)["rxInfo"])
    assert gw["gatewayId"] == "0016c001ff4d5e6f"                 # higher SNR wins
    assert csb.best_gateway([]) is None


def test_child_ids_follow_the_provisioning_rule():
    assert csb.child_id("A8-40-41-4E-C1-B2-C3-D4") == "lw-b2c3d4"
    assert sdk_hub.RADIOS["lorawan"] == "lw"
    from historian import provision
    assert provision.RADIOS == sdk_hub.RADIOS


# ── adding a device ──────────────────────────────────────────────────────────


class FakeChirpStackApi:
    """ChirpStack's API, as the bridge's ChirpStackApi interface sees it."""

    def __init__(self, profiles=None):
        self.calls = []
        self.apps = []
        self.profiles = profiles if profiles is not None else [
            {"id": "dp-1", "name": "Dragino LHT65N EU868"}, {"id": "dp-2", "name": "Milesight EM300-TH"}]

    def tenants(self):
        return [{"id": TENANT, "name": "ChirpStack"}]

    def applications(self, tenant_id):
        return list(self.apps)

    def create_application(self, tenant_id, name):
        self.calls.append(("create_application", tenant_id, name))
        self.apps.append({"id": "app-1", "name": name})
        return "app-1"

    def device_profiles(self, tenant_id):
        return self.profiles

    def create_device(self, **kw):
        self.calls.append(("create_device", kw))

    def set_keys(self, dev_eui, app_key):
        self.calls.append(("set_keys", dev_eui, app_key))

    def create_gateway(self, **kw):
        self.calls.append(("create_gateway", kw))


def test_adding_a_device_from_its_label_creates_it_in_chirpstack(capsys):
    api = FakeChirpStackApi()
    label = csb.parse_label("LW:D0:A840410000000101:A840414EC1B2C3D4:AABB1122:SDRAGINO")
    got = csb.add_device(api, TABLE, **label, app_key=APP_KEY.upper(), profile="dragino.lht65n", name="Cold room")
    assert got["child"] == "lw-b2c3d4" and got["application_id"] == "app-1" and got["device_profile_id"] == "dp-1"
    assert api.calls[0] == ("create_application", TENANT, "microscale")
    kind, dev = api.calls[1]
    assert dev == {"dev_eui": "a840414ec1b2c3d4", "join_eui": "a840410000000101", "name": "Cold room",
                   "application_id": "app-1", "device_profile_id": "dp-1",
                   "tags": {"microscale_profile": "dragino.lht65n"}}
    assert api.calls[2] == ("set_keys", "a840414ec1b2c3d4", APP_KEY)
    assert APP_KEY not in json.dumps(got) and APP_KEY not in capsys.readouterr().out

    # the application is made once; a second device goes in it
    csb.add_device(api, TABLE, dev_eui="a840414ec1b2c3d5", join_eui="a840410000000101", app_key=APP_KEY,
                   profile="milesight.em300-th", name=None)
    assert [c[0] for c in api.calls].count("create_application") == 1


def test_a_bad_label_or_key_is_refused_without_echoing_the_key():
    api = FakeChirpStackApi()
    with pytest.raises(ValueError):
        csb.parse_label("https://example.com/device")
    bad = "2b7e151628aed2a6abf7158809cf4f"                        # 30 hex digits
    with pytest.raises(ValueError) as e:
        csb.add_device(api, TABLE, dev_eui="a840414ec1b2c3d4", join_eui="a840410000000101", app_key=bad,
                       profile="dragino.lht65n", name=None)
    assert bad not in str(e.value)
    with pytest.raises(ValueError, match="no ChirpStack device profile"):
        csb.add_device(FakeChirpStackApi(profiles=[]), TABLE, dev_eui="a840414ec1b2c3d4",
                       join_eui="a840410000000101", app_key=APP_KEY, profile="dragino.lds02", name=None)
    assert not any(c[0] == "set_keys" for c in api.calls)


def test_the_rest_client_speaks_chirpstacks_api_and_keeps_the_key_out_of_errors():
    sent = []

    def http(method, url, body, headers):
        sent.append((method, url, body, headers))
        if url.endswith("/keys"):
            return 400, {"code": 3, "message": "object does not exist"}
        return 200, {"result": [{"id": TENANT}]} if method == "GET" else {}

    api = csb.RestChirpStack("http://127.0.0.1:8090/", "tok-123", http=http)
    assert api.tenants() == [{"id": TENANT}]
    api.create_device(dev_eui="a840414ec1b2c3d4", join_eui="a840410000000101", name="x",
                      application_id="app-1", device_profile_id="dp-1", tags={})
    with pytest.raises(csb.ChirpStackError) as e:
        api.set_keys("a840414ec1b2c3d4", APP_KEY)
    assert APP_KEY not in str(e.value) and "object does not exist" in str(e.value)
    assert sent[0][:2] == ("GET", "http://127.0.0.1:8090/api/tenants?limit=100")
    assert sent[0][3] == {"Grpc-Metadata-Authorization": "Bearer tok-123"}
    assert sent[1][1].endswith("/api/devices") and sent[1][2]["device"]["deviceProfileId"] == "dp-1"
    assert sent[2][1].endswith("/api/devices/a840414ec1b2c3d4/keys")
    assert sent[2][2] == {"deviceKeys": {"nwkKey": APP_KEY}}       # LoRaWAN 1.0.x AppKey


# ── hub setup ────────────────────────────────────────────────────────────────


def test_a_concentrator_is_declared_and_a_usb_one_found_by_its_id(capsys):
    ids = {"/dev/serial/by-id/usb-STMicroelectronics_Virtual_COM_Port-if00": ("0483", "5740"),
           "/dev/serial/by-id/usb-Silicon_Labs_CP2102N-if00": ("10c4", "ea60")}.get
    ports = sorted(["/dev/serial/by-id/usb-STMicroelectronics_Virtual_COM_Port-if00",
                    "/dev/serial/by-id/usb-Silicon_Labs_CP2102N-if00"])
    assert setup.detect_lorawan({}, ports, ids) == {}
    assert "may be a LoRaWAN concentrator" in capsys.readouterr().out
    got = setup.detect_lorawan({"lorawan": {"concentrator": "usb"}}, ports, ids)["lorawan"]
    assert got["port"].endswith("STMicroelectronics_Virtual_COM_Port-if00") and got["adapter"] == "usb"
    got = setup.detect_lorawan({"lorawan": {"concentrator": "spi"}}, ports, ids)["lorawan"]
    assert (got["port"], got["adapter"], got["reset_gpio"], got["chirpstack"]) == ("/dev/spidev0.0", "spi", 17, "hub")
    assert setup.detect_lorawan({"lorawan": {"concentrator": "usb"}}, ports[1:], ids) == {}
    with pytest.raises(SystemExit):
        setup.detect_lorawan({"lorawan": {"concentrator": "i2c"}}, ports, ids)


@pytest.fixture
def deploy(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "hub.yaml").write_text(yaml.safe_dump({
        "hub": {"api": "https://iot.microscale.net/api"},
        "lorawan": {"concentrator": "usb", "devices": {TANK: {"name": "Roof tank", "tank": {"empty_m": 2.5, "full_m": 0.5}}}}}))
    return tmp_path


def test_setup_writes_the_lorawan_configs_and_keeps_the_concentrator_from_the_probes(deploy):
    usb = "/dev/serial/by-id/usb-STMicroelectronics_Virtual_COM_Port-if00"
    asked = []

    def talk(port, baud, send):
        asked.append(port)
        return b""

    got = setup.setup(deploy, ports=[usb, "/dev/other"], talk=talk, usb_ids={usb: ("0483", "5740")}.get)
    assert got["radios"]["lorawan"]["port"] == usb and usb not in asked
    conf = deploy / "config"
    env = dict(line.split("=", 1) for line in (deploy / ".env").read_text().splitlines()
               if line and not line.startswith("#"))
    assert env["COMPOSE_PROFILES"] == "lorawan"
    assert (env["LORAWAN_PORT"], env["LORAWAN_COM_TYPE"], env["LORAWAN_GW_MQTT"]) == (usb, "USB", "tcp://127.0.0.1:1883")
    b = yaml.safe_load((conf / "run" / "chirpstack_bridge.yaml").read_text())
    assert b["hub"] == {"api": setup.LOCAL_API, "key_file": "/config/secrets/local.key"}
    assert b["broker"] == {"url": setup.LOCAL_BROKER} and "mqtt" not in b["chirpstack"]
    assert b["devices"][TANK]["tank"] == {"empty_m": 2.5, "full_m": 0.5}
    secret_env = conf / "secrets" / "lorawan.env"
    assert secret_env.stat().st_mode & 0o077 == 0
    lw = dict(line.split("=", 1) for line in secret_env.read_text().splitlines() if "=" in line)
    assert lw["MQTT_PASSWORD"] == (conf / "secrets" / "hub.pw").read_text().strip()
    assert lw["POSTGRES_PASSWORD"] == lw["CHIRPSTACK_PG_PASSWORD"] and len(lw["CHIRPSTACK_API_SECRET"]) > 30
    # ChirpStack's configs read the secrets by name, and hold none
    for f in (ROOT / "deploy" / "hub" / "config" / "lorawan").rglob("*.toml"):
        assert "secret=\"$CHIRPSTACK_API_SECRET\"" in f.read_text() or "chirpstack.toml" not in f.name
    first = lw["CHIRPSTACK_API_SECRET"]

    # ChirpStack on our VM instead: the gateway side only, and the bridge reads the cloud's events
    hub_yaml = yaml.safe_load((conf / "hub.yaml").read_text())
    hub_yaml["lorawan"] = {"concentrator": "spi", "chirpstack": "cloud",
                           "cloud": {"mqtt": "wss://lorawan.example/mqtt", "gateway_mqtt": "wss://lorawan.example/gw",
                                     "username": "site-1", "application": "app-7"}}
    (conf / "hub.yaml").write_text(yaml.safe_dump(hub_yaml))
    setup.setup(deploy, ports=[], talk=talk, usb_ids=lambda p: None)
    env = dict(line.split("=", 1) for line in (deploy / ".env").read_text().splitlines()
               if line and not line.startswith("#"))
    assert env["COMPOSE_PROFILES"] == "lorawan-cloud" and env["LORAWAN_GW_MQTT"] == "wss://lorawan.example/gw"
    b = yaml.safe_load((conf / "run" / "chirpstack_bridge.yaml").read_text())
    assert b["chirpstack"]["mqtt"]["url"] == "wss://lorawan.example/mqtt"
    assert b["chirpstack"]["applications"] == ["app-7"]
    lw = dict(line.split("=", 1) for line in secret_env.read_text().splitlines() if "=" in line)
    assert lw["INTEGRATION__MQTT__AUTH__GENERIC__USERNAME"] == "site-1"
    assert lw["CHIRPSTACK_API_SECRET"] == first                  # made once


def test_the_lorawan_templates_are_eu868():
    base = ROOT / "deploy" / "hub" / "config" / "lorawan"
    gw = json.loads((base / "sx1302" / "global_conf.eu868.json").read_text())["SX130x_conf"]
    freqs = sorted(gw[f"radio_{gw[f'chan_multiSF_{i}']['radio']}"]["freq"] + gw[f"chan_multiSF_{i}"]["if"]
                   for i in range(8))
    assert freqs == [867100000, 867300000, 867500000, 867700000, 867900000, 868100000, 868300000, 868500000]
    assert gw["radio_0"]["tx_freq_min"] >= 863000000 and gw["radio_0"]["tx_freq_max"] <= 870000000
    region = (base / "chirpstack" / "region_eu868.toml").read_text()
    assert 'id="eu868"' in region and "rx2_frequency=869525000" in region
    assert 'enabled_regions=["eu868"]' in (base / "chirpstack" / "chirpstack.toml").read_text()


# ── round trips: a fake ChirpStack on a live broker, the real provisioning API ──


class FakeChirpStack:
    """ChirpStack's MQTT integration: publishes events, collects the downlinks queued for it."""

    def __init__(self, app):
        import paho.mqtt.client as mqtt
        self.app, self.down = app, []
        self.c = mqtt.Client(client_id=f"fake-cs-{uuid.uuid4().hex[:6]}")
        self.c.on_message = lambda c, u, m: self.down.append((m.topic, json.loads(m.payload)))
        self.c.connect("localhost", 1883)
        self.c.subscribe(f"application/{app}/device/+/command/down", qos=1)
        self.c.loop_start()
        time.sleep(0.2)

    def send(self, eui, kind, ev):
        payload = ev if isinstance(ev, (str, bytes)) else json.dumps(ev)
        self.c.publish(f"application/{self.app}/device/{eui}/event/{kind}", payload, qos=1).wait_for_publish()

    def stop(self):
        self.c.loop_stop()
        self.c.disconnect()


from test_device_keys import AUTH, client, dsn  # noqa: E402,F401 — fixtures: the API on Postgres
from test_zigbee2mqtt_hub import API, _http  # noqa: E402

SENSOR = "a840414ec1b2c3d4"          # Dragino LHT65N
RELAY = "a84041000018ab01"           # Dragino LT-22222-L
TANK = "a8404100001f7e51"            # Dragino LDDS75, with its tank's sizes in the bridge config


@pytest.fixture
def rig(client, broker, observer, tmp_path):  # noqa: F811
    site = f"forge-{uuid.uuid4().hex[:6]}"
    r = client.post("/keys", json={"site": site, "device": "hub-01", "role": "hub"}, headers=AUTH)
    assert r.status_code == 201, r.text
    app = str(uuid.uuid4())
    cfg = tmp_path / "chirpstack.yaml"
    cfg.write_text(yaml.safe_dump({
        "hub": {"api": API, "key": r.json()["key"]},
        "chirpstack": {"applications": [app]},
        "state_file": "lorawan-state.json",
        "command_timeout_s": 600,
        "devices": {TANK: {"tank": {"empty_m": 2.5, "full_m": 0.5}, "name": "Roof tank"}}}))
    clock = [1000.0]
    b = csb.ChirpStackBridge(cfg, http=_http(client), clock=lambda: clock[0])
    obs = observer(f"ms/{site}/#")
    cs = FakeChirpStack(app)
    b.start()
    time.sleep(0.5)
    yield {"b": b, "site": site, "obs": obs, "cs": cs, "app": app, "api": client, "clock": clock,
           "cfg": cfg, "tmp": tmp_path}
    cs.stop()
    b._client.loop_stop()
    b._client.disconnect()


def _joined(rig, eui, profile_name, name=""):
    b, cs = rig["b"], rig["cs"]
    child = csb.child_id(eui)
    cs.send(eui, "join", join_event(eui, rig["app"], profile_name, name))
    assert wait_for(lambda: (b.tick(), b.hub.covers(child))[1]), f"{child} never registered"
    time.sleep(1.0)                    # reconnected with the token that covers it
    b.tick()
    return child


def test_a_join_registers_the_device_and_its_uplinks_reach_canonical_topics(rig):
    b, obs, cs, site, app = rig["b"], rig["obs"], rig["cs"], rig["site"], rig["app"]
    child = _joined(rig, SENSOR, "Dragino LHT65N EU868", name="Cold room")
    assert child == "lw-b2c3d4"
    listed = {c["child"]: c for c in rig["api"].get(f"/hubs/{site}/hub-01/children", headers=AUTH).json()}
    assert listed[child]["radio"] == "lorawan" and listed[child]["address"] == SENSOR
    assert listed[child]["model"] == "dragino.lht65n" and listed[child]["name"] == "Cold room"

    ev = up_event(SENSOR, app, "Dragino LHT65N EU868", LHT65N, 7, t="2026-12-21T10:15:30.123456789Z")
    cs.send(SENSOR, "up", ev)
    t = f"ms/{site}/{child}"
    assert wait_for(lambda: obs.env(f"{t}/main/environment.humidity"))
    temp = obs.env(f"{t}/main/environment.temperature")
    assert temp["v"] == 26.71 and temp["u"] == "Cel" and temp["t"] == 1797848130123   # the uplink's time
    assert wait_for(lambda: obs.env(f"{t}/main/device.snr"))
    assert obs.env(f"{t}/main/device.rssi")["v"] == -88.0 and obs.env(f"{t}/main/device.snr")["v"] == 9.25
    assert obs.env(f"{t}/probe/environment.temperature") is None   # 327.67: no probe fitted
    meta = json.loads(obs.seen[f"{t}/$meta"])
    assert (meta["via"], meta["radio"], meta["address"], meta["model"]) == ("hub-01", "lorawan", SENSOR, "dragino.lht65n")
    assert {"environment.temperature", "environment.humidity", "device.rssi", "device.snr"} <= \
        set(next(c for c in meta["channels"] if c["id"] == "main")["points"])

    # battery from ChirpStack's status event (the device's answer to DevStatusReq)
    cs.send(SENSOR, "status", status_event(SENSOR, app, "Dragino LHT65N EU868", 87.5))
    assert wait_for(lambda: obs.env(f"{t}/main/device.battery"))
    assert obs.env(f"{t}/main/device.battery")["v"] == 87.5
    obs.seen.pop(f"{t}/main/device.battery")
    cs.send(SENSOR, "status", status_event(SENSOR, app, "Dragino LHT65N EU868", 0, unavailable=True))
    time.sleep(0.4)
    assert f"{t}/main/device.battery" not in obs.seen


def test_an_uplink_is_published_once(rig):
    b, obs, cs, site, app = rig["b"], rig["obs"], rig["cs"], rig["site"], rig["app"]
    child = _joined(rig, SENSOR, "Dragino LHT65N EU868")
    t = f"ms/{site}/{child}/main/environment.temperature"
    ev = up_event(SENSOR, app, "Dragino LHT65N EU868", LHT65N, 10)
    cs.send(SENSOR, "up", ev)
    assert wait_for(lambda: obs.env(t))
    obs.seen.pop(t)

    cs.send(SENSOR, "up", ev)                                       # redelivered: same deduplication id
    stale = up_event(SENSOR, app, "Dragino LHT65N EU868", {**LHT65N, "TempC_SHT": "99.0"}, 10,
                     t="2026-12-21T09:00:00Z")                      # a frame counter it has had, older
    cs.send(SENSOR, "up", stale)
    time.sleep(0.5)
    assert t not in obs.seen

    cs.send(SENSOR, "up", up_event(SENSOR, app, "Dragino LHT65N EU868", {**LHT65N, "TempC_SHT": "21.5"}, 11))
    assert wait_for(lambda: (obs.env(t) or {}).get("v") == 21.5)

    # it rejoins (battery change): its counter starts again and is taken
    cs.send(SENSOR, "join", join_event(SENSOR, app, "Dragino LHT65N EU868"))
    cs.send(SENSOR, "up", up_event(SENSOR, app, "Dragino LHT65N EU868", {**LHT65N, "TempC_SHT": "22.5"}, 0))
    assert wait_for(lambda: (obs.env(t) or {}).get("v") == 22.5)

    # the counters survive a restart of the bridge
    b._save_state(force=True)
    st = json.loads((rig["tmp"] / "lorawan-state.json").read_text())
    assert st["devices"][SENSOR]["fcnt"] == 0
    assert stat.S_IMODE((rig["tmp"] / "lorawan-state.json").stat().st_mode) == 0o600


def test_an_uplink_before_registration_is_held_until_the_device_is_covered(rig):
    b, obs, cs, site, app = rig["b"], rig["obs"], rig["cs"], rig["site"], rig["app"]
    # no join seen (the device joined before the bridge started): its first uplink registers it
    cs.send(TANK, "up", up_event(TANK, app, "Dragino LDDS75", LDDS75, 412))
    child = csb.child_id(TANK)
    assert wait_for(lambda: (b.tick(), b.hub.covers(child))[1])
    time.sleep(1.0)
    t = f"ms/{site}/{child}/main"
    assert wait_for(lambda: (b.tick(), obs.env(f"{t}/level.distance"))[1])
    assert obs.env(f"{t}/level.distance")["v"] == 1.752 and obs.env(f"{t}/level.distance")["u"] == "m"
    # the tank's sizes are in its bridge row: 2.5 m empty, 0.5 m full
    assert wait_for(lambda: obs.env(f"{t}/level.fraction"))
    assert obs.env(f"{t}/level.fraction")["v"] == pytest.approx(0.374)
    meta = json.loads(obs.seen[f"ms/{site}/{child}/$meta"])
    assert meta["name"] == "Roof tank"


def test_a_device_with_no_row_reports_signal_and_logs_its_fields_once(rig, capsys):
    b, obs, cs, site, app = rig["b"], rig["obs"], rig["cs"], rig["site"], rig["app"]
    eui = "70b3d57ed0051234"
    child = _joined(rig, eui, "Acme Air Quality 3000")
    t = f"ms/{site}/{child}/main"
    cs.send(eui, "up", up_event(eui, app, "Acme Air Quality 3000", {"pm25": 14, "temperature": 28.1}, 1))
    assert wait_for(lambda: obs.env(f"{t}/device.rssi"))
    cs.send(eui, "up", up_event(eui, app, "Acme Air Quality 3000", {"pm25": 15, "temperature": 28.0}, 2))
    time.sleep(0.5)
    assert obs.env(f"{t}/environment.temperature") is None          # never guessed from a field name
    out = capsys.readouterr().out
    assert out.count("fields not mapped") == 1 and "pm25, temperature" in out
    meta = json.loads(obs.seen[f"ms/{site}/{child}/$meta"])
    assert meta["model"] == "lorawan.acme-air-quality-3000"

    # a row's unknown fields are logged once too
    child2 = _joined(rig, SENSOR, "Dragino LHT65N")
    cs.send(SENSOR, "up", up_event(SENSOR, app, "Dragino LHT65N", {**LHT65N, "Mystery": 1}, 1))
    cs.send(SENSOR, "up", up_event(SENSOR, app, "Dragino LHT65N", {**LHT65N, "Mystery": 2}, 2))
    assert wait_for(lambda: obs.env(f"ms/{site}/{child2}/main/environment.temperature"))
    time.sleep(0.3)
    out = capsys.readouterr().out
    assert out.count("Mystery") == 1 and "not in row dragino.lht65n" in out


def test_malformed_events_are_ignored(rig):
    b, obs, cs, site, app = rig["b"], rig["obs"], rig["cs"], rig["site"], rig["app"]
    child = _joined(rig, SENSOR, "Dragino LHT65N")
    cs.send(SENSOR, "up", "{not json")
    cs.send(SENSOR, "up", "[1, 2, 3]")
    cs.send(SENSOR, "up", up_event(SENSOR, app, "Dragino LHT65N", "not an object", 1))
    cs.send(SENSOR, "up", up_event(SENSOR, app, "Dragino LHT65N", {**LHT65N, "Hum_SHT": "n/a"}, 2))  # not a number
    cs.send(SENSOR, "status", status_event(SENSOR, app, "Dragino LHT65N", 250))   # out of device.battery's range
    cs.send("not-an-eui", "up", up_event("not-an-eui", app, "Dragino LHT65N", LHT65N, 3))
    cs.send(SENSOR, "txack", {"downlinkId": 1, "time": _stamp()})
    time.sleep(0.5)
    t = f"ms/{site}/{child}/main"
    assert obs.env(f"{t}/environment.humidity") is None and obs.env(f"{t}/device.battery") is None
    assert obs.env(f"{t}/environment.temperature")["v"] == 26.71    # the good half of the last uplink
    cs.send(SENSOR, "up", up_event(SENSOR, app, "Dragino LHT65N", LHT65N, 4))   # still working
    assert wait_for(lambda: obs.env(f"{t}/environment.humidity"))


def test_a_relay_command_is_queued_as_a_downlink_and_acked_when_the_device_reports_it(rig):
    b, obs, cs, site, app = rig["b"], rig["obs"], rig["cs"], rig["site"], rig["app"]
    child = _joined(rig, RELAY, "Dragino LT-22222-L EU868")
    t = f"ms/{site}/{child}"
    cs.send(RELAY, "up", up_event(RELAY, app, "Dragino LT-22222-L EU868", LT22222, 1))
    assert wait_for(lambda: obs.env(f"{t}/ro1/device.relay"))
    meta = json.loads(obs.seen[f"{t}/$meta"])
    assert {c["id"] for c in meta["channels"]} == {"main", "ro1", "ro2"}

    obs.publish(f"{t}/ro1/device.relay/cmd", json.dumps({"v": "on", "id": "c-1"}), qos=1)
    assert wait_for(lambda: cs.down)
    topic, down = cs.down[0]
    assert topic == f"application/{app}/device/{RELAY}/command/down"
    assert down == {"devEui": RELAY, "confirmed": False, "fPort": 2,
                    "data": base64.b64encode(bytes.fromhex("030111")).decode()}
    assert obs.env(f"{t}/ro1/device.relay/ack") is None             # not until the device says so

    cs.send(RELAY, "up", up_event(RELAY, app, "Dragino LT-22222-L EU868", {**LT22222, "RO1_status": "ON"}, 2))
    assert wait_for(lambda: obs.env(f"{t}/ro1/device.relay/ack"))
    assert obs.env(f"{t}/ro1/device.relay/ack")["ok"] is True
    assert wait_for(lambda: (obs.env(f"{t}/ro1/device.relay") or {}).get("cid") == "c-1")
    assert obs.env(f"{t}/ro1/device.relay")["v"] == "on"


def test_commands_a_device_cannot_take_are_refused_and_an_unheard_one_times_out(rig):
    b, obs, cs, site, app, clock = rig["b"], rig["obs"], rig["cs"], rig["site"], rig["app"], rig["clock"]
    relay = _joined(rig, RELAY, "Dragino LT-22222-L")
    sensor = _joined(rig, SENSOR, "Dragino LHT65N")
    obs.publish(f"ms/{site}/{sensor}/main/device.relay/cmd", json.dumps({"v": "on", "id": "c-2"}), qos=1)
    obs.publish(f"ms/{site}/{relay}/ro1/light.brightness/cmd", json.dumps({"v": 50, "id": "c-3"}), qos=1)
    obs.publish(f"ms/{site}/{relay}/ro1/device.relay/cmd", json.dumps({"v": "maybe", "id": "c-4"}), qos=1)
    assert wait_for(lambda: obs.env(f"ms/{site}/{sensor}/main/device.relay/ack"))
    assert obs.env(f"ms/{site}/{sensor}/main/device.relay/ack")["err"] == "not_writable"
    assert wait_for(lambda: obs.env(f"ms/{site}/{relay}/ro1/light.brightness/ack"))
    assert obs.env(f"ms/{site}/{relay}/ro1/light.brightness/ack")["err"] == "not_writable"
    assert wait_for(lambda: obs.env(f"ms/{site}/{relay}/ro1/device.relay/ack"))
    assert obs.env(f"ms/{site}/{relay}/ro1/device.relay/ack")["err"] == "out_of_range"
    assert cs.down == []

    obs.publish(f"ms/{site}/{relay}/ro2/device.relay/cmd", json.dumps({"v": "off", "id": "c-5"}), qos=1)
    assert wait_for(lambda: cs.down)
    assert base64.b64decode(cs.down[0][1]["data"]) == bytes.fromhex("031100")
    clock[0] += 601                                                 # past command_timeout_s
    b.tick()
    assert wait_for(lambda: obs.env(f"ms/{site}/{relay}/ro2/device.relay/ack"))
    ack = obs.env(f"ms/{site}/{relay}/ro2/device.relay/ack")
    assert ack["ok"] is False and ack["err"] == "unreachable"
