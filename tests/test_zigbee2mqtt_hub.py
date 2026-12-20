"""Hub mode (docs/radios.md §3, step 5): a fake Zigbee2MQTT -> the bridge logging in with ONE
hub key -> canonical topics, against the REAL provisioning API (historian/provision.py on a
throwaway Postgres, as in test_device_keys.py) and a live broker. No config row per device:
the bridge reads Z2M's own device list, registers each device as a child of the hub, and
reconnects with the token that covers them.

The local test broker does not check tokens (EMQX does, tests/test_emqx_acl.py); here we check
that the bridge CONNECTS with the token that covers its children, which is what EMQX enforces.
"""
import json
import time
import uuid

import paho.mqtt.client as mqtt
import pytest

from conftest import wait_for
from test_device_keys import AUTH, client, dsn  # noqa: F401 — fixtures: the API on Postgres

API = "http://api.test"


def _http(api_client):
    def http(method, url, body, headers):
        r = api_client.request(method, url[len(API):], json=body, headers=headers)
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, None
    return http


def _devices(base: str) -> list[dict]:
    return [
        {"ieee_address": "0x00124b0000000001", "type": "Coordinator", "friendly_name": "Coordinator"},
        {"ieee_address": "0x00158d0004a1b2c3", "type": "EndDevice", "friendly_name": "office_climate",
         "interview_completed": True, "manufacturer": "LUMI", "model_id": "lumi.weather",
         "definition": {"vendor": "Aqara", "model": "WSDCGQ11LM", "exposes": [
             {"type": "numeric", "property": "temperature"}, {"type": "numeric", "property": "humidity"},
             {"type": "numeric", "property": "battery"}, {"type": "numeric", "property": "voltage"}]}},
        {"ieee_address": "0x54ef441000d4e5f6", "type": "Router", "friendly_name": "pump_plug",
         "interview_completed": True,
         "definition": {"vendor": "Aqara", "model": "SP-EUC01", "exposes": [
             {"type": "switch", "features": [{"type": "binary", "property": "state"}]},
             {"type": "numeric", "property": "power"}, {"type": "numeric", "property": "energy"}]}},
        {"ieee_address": "0x60a423fffe0a0b0c", "type": "EndDevice", "friendly_name": "half_paired",
         "interview_completed": False},
    ]


@pytest.fixture
def rig(client, broker, observer, tmp_path):  # noqa: F811
    site = f"forge-{uuid.uuid4().hex[:6]}"
    r = client.post("/keys", json={"site": site, "device": "hub-01", "role": "hub"}, headers=AUTH)
    assert r.status_code == 201, r.text
    key = r.json()["key"]
    base = f"z2mhub_{uuid.uuid4().hex[:6]}"

    # Z2M's retained device list, and a fake Z2M that answers permit_join like the real one
    fake = mqtt.Client(client_id=f"fake-z2m-{uuid.uuid4().hex[:6]}")
    asked: list[dict] = []

    def on_msg(c, u, m):
        if m.topic.endswith("bridge/request/permit_join"):
            req = json.loads(m.payload)
            asked.append(req)
            end = int((time.time() + req["time"]) * 1000) if req["time"] else None
            c.publish(f"{base}/bridge/info", json.dumps(
                {"permit_join": bool(req["time"]), "permit_join_end": end}), qos=1, retain=True)

    fake.on_message = on_msg
    fake.connect("localhost", 1883)
    fake.subscribe(f"{base}/bridge/request/#", qos=1)
    fake.loop_start()
    fake.publish(f"{base}/bridge/devices", json.dumps(_devices(base)), qos=1, retain=True)

    cfg = tmp_path / "hub.yaml"
    cfg.write_text(f"""
hub: {{ api: {API}, key: {key} }}
z2m_base: {base}
devices:
  pump-house: {{ ieee: "0x54ef441000d4e5f6", source: grid }}
""")
    from adapters.zigbee2mqtt_bridge import Zigbee2MqttBridge
    bridge = Zigbee2MqttBridge(cfg, http=_http(client))
    obs = observer(f"ms/{site}/#")
    bridge.start()
    yield {"bridge": bridge, "site": site, "base": base, "fake": fake, "asked": asked,
           "obs": obs, "api": client, "key": key}
    fake.publish(f"{base}/bridge/devices", None, retain=True)
    fake.publish(f"{base}/bridge/info", None, retain=True)
    fake.loop_stop()
    fake.disconnect()
    bridge._client.loop_stop()
    bridge._client.disconnect()


def _ticks_until(bridge, cond, timeout=8.0):
    def step():
        bridge.tick()
        return cond()
    return wait_for(step, timeout)


def _settled(bridge, children: set[str]) -> None:
    """Registered, and reconnected with the new token (a reading or command sent while the
    bridge reconnects is missed; Z2M and the dashboard both send again)."""
    assert _ticks_until(bridge, lambda: children <= bridge.hub.children and children <= set(bridge._by_id))
    time.sleep(1.0)


def test_devices_register_as_children_and_publish_on_canonical_topics(rig):
    b, site, obs, base = rig["bridge"], rig["site"], rig["obs"], rig["base"]
    # the Aqara gets the API's own id; the plug the id its override row gives it
    assert _ticks_until(b, lambda: {"zb-a1b2c3", "pump-house"} <= b.hub.children)
    assert "zb-0a0b0c" not in b.hub.children            # not interviewed yet: not registered
    listed = rig["api"].get(f"/hubs/{site}/hub-01/children", headers=AUTH).json()
    by_child = {c["child"]: c for c in listed}
    assert by_child["zb-a1b2c3"]["model"] == "aqara.wsdcgq11lm"
    assert by_child["pump-house"]["address"] == "0x54ef441000d4e5f6"

    # reconnected with the token that covers them (EMQX reads the ACL from it)
    assert b._client._password.decode() == b.hub.token

    _settled(b, {"zb-a1b2c3", "pump-house"})
    fake = rig["fake"]
    fake.publish(f"{base}/office_climate", json.dumps({"temperature": 26.4, "humidity": 58, "battery": 97,
                                                      "voltage": 2995}), qos=1)
    fake.publish(f"{base}/pump_plug", json.dumps({"state": "ON", "power": 640, "energy": 1.5}), qos=1)
    assert wait_for(lambda: obs.env(f"ms/{site}/pump-house/main/electrical.energy"))
    assert wait_for(lambda: obs.env(f"ms/{site}/zb-a1b2c3/main/environment.temperature"))
    assert obs.env(f"ms/{site}/zb-a1b2c3/main/environment.temperature")["v"] == 26.4
    assert obs.env(f"ms/{site}/zb-a1b2c3/main/electrical.voltage") is None   # a cell, not mains
    assert obs.env(f"ms/{site}/pump-house/main/electrical.active_power")["src"] == "grid"
    assert obs.env(f"ms/{site}/pump-house/main/device.relay")["v"] == "on"

    meta = json.loads(obs.seen[f"ms/{site}/zb-a1b2c3/$meta"])
    assert (meta["via"], meta["radio"], meta["address"]) == ("hub-01", "zigbee", "0x00158d0004a1b2c3")
    hub = json.loads(obs.seen[f"ms/{site}/hub-01/$meta"])
    assert hub["role"] == "gateway"
    assert wait_for(lambda: (obs.env(f"ms/{site}/hub-01/main/hub.children") or {}).get("v") == 2)
    assert obs.seen.get(f"ms/{site}/hub-01/$online") == "true"


def test_a_relay_write_reaches_zigbee2mqtt(rig):
    b, site, obs, base, fake = rig["bridge"], rig["site"], rig["obs"], rig["base"], rig["fake"]
    _settled(b, {"pump-house"})
    got = []
    fake.message_callback_add(f"{base}/pump_plug/set", lambda c, u, m: got.append(json.loads(m.payload)))
    fake.subscribe(f"{base}/pump_plug/set", qos=1)
    time.sleep(0.3)
    obs.publish(f"ms/{site}/pump-house/main/device.relay/cmd", json.dumps("off"), qos=1)
    assert wait_for(lambda: {"state": "OFF"} in got)


def test_add_a_device_opens_joining_and_reports_the_seconds_left(rig):
    b, site, obs = rig["bridge"], rig["site"], rig["obs"]
    _settled(b, {"zb-a1b2c3", "pump-house"})
    obs.publish(f"ms/{site}/hub-01/main/hub.permit_join/cmd", json.dumps(120), qos=1)
    assert wait_for(lambda: rig["asked"] and rig["asked"][-1]["time"] == 120)
    assert wait_for(lambda: (obs.env(f"ms/{site}/hub-01/main/hub.permit_join") or {}).get("v", 0) > 100)
    assert obs.env(f"ms/{site}/hub-01/main/hub.permit_join")["u"] == "s"
    obs.publish(f"ms/{site}/hub-01/main/hub.permit_join/cmd", json.dumps(0), qos=1)
    assert wait_for(lambda: (obs.env(f"ms/{site}/hub-01/main/hub.permit_join") or {}).get("v") == 0)


def test_a_device_that_joins_later_is_registered_without_a_restart(rig):
    b, site, obs, base, fake = rig["bridge"], rig["site"], rig["obs"], rig["base"], rig["fake"]
    assert _ticks_until(b, lambda: len(b.hub.children) == 2)
    devices = _devices(base)
    devices[3]["interview_completed"] = True
    devices[3]["definition"] = {"vendor": "Microscale", "model": "range-extender",
                                "exposes": []}
    fake.publish(f"{base}/bridge/devices", json.dumps(devices), qos=1, retain=True)
    assert _ticks_until(b, lambda: b.hub.covers("zb-0a0b0c") and "zb-0a0b0c" in b._by_id)
    assert wait_for(lambda: f"ms/{site}/zb-0a0b0c/$meta" in obs.seen)
    assert json.loads(obs.seen[f"ms/{site}/zb-0a0b0c/$meta"])["model"] == "microscale.range-extender"
    assert wait_for(lambda: (obs.env(f"ms/{site}/hub-01/main/hub.children") or {}).get("v") == 3)


def test_naming_a_device_renames_it_in_zigbee2mqtt_and_saves_it(rig):
    b, site, obs, base, fake = rig["bridge"], rig["site"], rig["obs"], rig["base"], rig["fake"]
    _settled(b, {"zb-a1b2c3", "pump-house"})
    devices = _devices(base)
    asked: list[dict] = []

    def rename(c, u, m):            # what Zigbee2MQTT does: rename, then list the devices again
        req = json.loads(m.payload)
        asked.append(req)
        for e in devices:
            if req["from"] in (e["ieee_address"], e["friendly_name"]):
                e["friendly_name"] = req["to"]
        c.publish(f"{base}/bridge/response/device/rename", json.dumps({"status": "ok", "data": req}), qos=1)
        c.publish(f"{base}/bridge/devices", json.dumps(devices), qos=1, retain=True)
    fake.message_callback_add(f"{base}/bridge/request/device/rename", rename)
    password = b._client._password

    t = f"ms/{site}/zb-a1b2c3"
    obs.publish(f"{t}/main/device.name/cmd", json.dumps("a/b"), qos=1)              # not a name
    obs.publish(f"{t}/main/device.name/cmd", json.dumps("pump_plug"), qos=1)        # another device's
    obs.publish(f"{t}/main/device.name/cmd", json.dumps("  Office   climate "), qos=1)
    assert wait_for(lambda: asked)
    time.sleep(0.5)
    assert asked == [{"from": "0x00158d0004a1b2c3", "to": "Office climate", "homeassistant_rename": True}]

    assert _ticks_until(b, lambda: json.loads(obs.seen.get(f"{t}/$meta", "{}")).get("name") == "Office climate")
    listed = {c["child"]: c for c in rig["api"].get(f"/hubs/{site}/hub-01/children", headers=AUTH).json()}
    assert listed["zb-a1b2c3"]["name"] == "Office climate"
    assert b._client._password == password          # a name needs no new token, so no reconnect
    # Zigbee2MQTT now publishes under the new name; the readings still reach the same device
    fake.publish(f"{base}/Office climate", json.dumps({"temperature": 21.5}), qos=1)
    assert wait_for(lambda: (obs.env(f"{t}/main/environment.temperature") or {}).get("v") == 21.5)


def _forge_board() -> dict:
    """A Forge Zigbee board as Zigbee2MQTT lists it once the generated converter
    (Forge src/lib/render/zigbee-converter.ts) is loaded: each endpoint named after its part."""
    def num(name, ep):
        return {"type": "numeric", "name": name, "property": f"{name}_{ep}", "endpoint": ep}

    def relay(ep):
        return {"type": "switch", "endpoint": ep, "features": [
            {"type": "binary", "name": "state", "property": f"state_{ep}", "endpoint": ep}]}
    return {"ieee_address": "0x404ccafffe11aa22", "type": "Router", "friendly_name": "greenhouse",
            "interview_completed": True,
            "definition": {"vendor": "Microscale", "model": "forge-greenhouse", "exposes": [
                num("temperature", "dht22"), num("humidity", "dht22"),
                num("pressure", "bme280_pressure"), relay("relay_4ch_1"), relay("relay_4ch_2"),
                num("soil_moisture", "soil"),
                {"type": "binary", "name": "contact", "property": "contact"},
                {"type": "binary", "name": "occupancy", "property": "occupancy_pir", "endpoint": "pir"},
                {"type": "enum", "name": "identify", "property": "identify"}]}}


def test_a_forge_board_publishes_each_part_on_its_own_channel(rig):
    b, site, obs, base, fake = rig["bridge"], rig["site"], rig["obs"], rig["base"], rig["fake"]
    fake.publish(f"{base}/bridge/devices", json.dumps(_devices(base) + [_forge_board()]), qos=1, retain=True)
    _settled(b, {"zb-11aa22"})
    fake.publish(f"{base}/greenhouse", json.dumps({
        "temperature_dht22": 29.5, "humidity_dht22": 71, "pressure_bme280_pressure": 1008.2,
        "state_relay_4ch_1": "ON", "state_relay_4ch_2": "OFF", "soil_moisture_soil": 412,
        "contact": False, "occupancy_pir": True}), qos=1)
    t = f"ms/{site}/zb-11aa22"
    assert wait_for(lambda: obs.env(f"{t}/dht22/environment.temperature"))
    assert obs.env(f"{t}/dht22/environment.temperature")["v"] == 29.5
    assert obs.env(f"{t}/dht22/environment.humidity")["v"] == 71
    assert obs.env(f"{t}/bme280_pressure/environment.pressure")["v"] == 1008.2
    assert obs.env(f"{t}/relay_4ch_1/device.relay")["v"] == "on"
    assert obs.env(f"{t}/relay_4ch_2/device.relay")["v"] == "off"
    assert obs.env(f"{t}/pir/environment.occupancy")["v"] == 1
    assert obs.env(f"{t}/main/environment.contact")["v"] == "open"
    assert obs.env(f"{t}/main/environment.temperature") is None      # not on main
    # a labelled analog reading has no canonical metric yet: withheld, not guessed
    assert not [k for k in obs.seen if k.startswith(f"{t}/soil/")]

    assert wait_for(lambda: {c["id"] for c in json.loads(obs.seen[f"{t}/$meta"])["channels"]}
                    >= {"main", "dht22", "relay_4ch_1", "relay_4ch_2", "pir"})
    chans = {c["id"]: c["points"] for c in json.loads(obs.seen[f"{t}/$meta"])["channels"]}
    assert chans["relay_4ch_2"] == ["device.relay"]
    assert set(chans["dht22"]) == {"environment.temperature", "environment.humidity"}

    # a write to one relay channel reaches that endpoint only
    got = []
    fake.message_callback_add(f"{base}/greenhouse/set", lambda c, u, m: got.append(json.loads(m.payload)))
    fake.subscribe(f"{base}/greenhouse/set", qos=1)
    time.sleep(0.3)
    obs.publish(f"{t}/relay_4ch_2/device.relay/cmd", json.dumps("on"), qos=1)
    assert wait_for(lambda: {"state_relay_4ch_2": "ON"} in got)
    obs.publish(f"{t}/main/device.relay/cmd", json.dumps("on"), qos=1)   # the board has no main relay
    time.sleep(0.5)
    assert got == [{"state_relay_4ch_2": "ON"}]


def test_another_hubs_device_is_refused_once_and_left_alone(client, broker, observer, tmp_path):  # noqa: F811
    site = f"forge-{uuid.uuid4().hex[:6]}"
    keys = {}
    for hub in ("hub-01", "hub-02"):
        r = client.post("/keys", json={"site": site, "device": hub, "role": "hub"}, headers=AUTH)
        keys[hub] = r.json()["key"]
    # hub-02 already has the Aqara
    tok = client.post("/token", json={"key": keys["hub-02"]}).json()["token"]
    r = client.post("/hub/children", json={"radio": "zigbee", "address": "0x00158d0004a1b2c3"},
                    headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 201

    base = f"z2mhub_{uuid.uuid4().hex[:6]}"
    pub = mqtt.Client(client_id=f"pub-{uuid.uuid4().hex[:6]}")
    pub.connect("localhost", 1883)
    pub.loop_start()
    pub.publish(f"{base}/bridge/devices", json.dumps(_devices(base)), qos=1, retain=True)
    calls = []
    http = _http(client)

    def counting(method, url, body, headers):
        calls.append(url)
        return http(method, url, body, headers)

    cfg = tmp_path / "hub.yaml"
    cfg.write_text(f"hub: {{ api: {API}, key: {keys['hub-01']} }}\nz2m_base: {base}\n")
    from adapters.zigbee2mqtt_bridge import Zigbee2MqttBridge
    b = Zigbee2MqttBridge(cfg, http=counting)
    b.start()
    try:
        assert _ticks_until(b, lambda: "zb-d4e5f6" in b.hub.children)
        assert "0x00158d0004a1b2c3" in b.hub.refused
        assert "hub-02" in b.hub.refused["0x00158d0004a1b2c3"]
        n = sum(1 for u in calls if u.endswith("/hub/children"))
        pub.publish(f"{base}/bridge/devices", json.dumps(_devices(base)), qos=1, retain=True)
        for _ in range(5):
            b.tick()
            time.sleep(0.1)
        assert sum(1 for u in calls if u.endswith("/hub/children")) == n    # not asked again
        assert "zb-a1b2c3" not in b._by_id
    finally:
        pub.publish(f"{base}/bridge/devices", None, retain=True)
        pub.loop_stop()
        b._client.loop_stop()
        b._client.disconnect()


def test_a_device_key_is_not_a_hub_key(client, tmp_path):  # noqa: F811
    r = client.post("/keys", json={"site": "forge-x", "device": "batmon-01"}, headers=AUTH)
    cfg = tmp_path / "hub.yaml"
    cfg.write_text(f"hub: {{ api: {API}, key: {r.json()['key']} }}\n")
    from adapters.zigbee2mqtt_bridge import Zigbee2MqttBridge
    from iotcore.hub import HubError
    with pytest.raises(HubError, match="not a hub key"):
        Zigbee2MqttBridge(cfg, http=_http(client))
