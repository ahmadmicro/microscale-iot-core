"""The Home Assistant bridge (adapters/home_assistant_bridge.py) on a hub key: a simulated Home
Assistant speaking its real WebSocket API -> canonical topics, commands -> HA service calls,
against the REAL provisioning API (as tests/test_zigbee2mqtt_hub.py) and a live broker."""
import json
import threading
import time
import uuid

import pytest
import yaml

from conftest import wait_for
from iotcore import schema
from test_device_keys import AUTH, client, dsn  # noqa: F401 — fixtures: the API on Postgres
from test_zigbee2mqtt_hub import API, _http

from adapters import home_assistant_bridge as hab

PLUG = "0f3c1d2e4b5a69788796a5b4c3d2e1f0"      # HA device ids: 32 hex
CLIMATE = "aa11bb22cc33dd44ee55ff6677889900"
GANG = "1234567890abcdef1234567890ab2222"
UNLABELLED = "ffffffffffffffffffffffffff000001"
OWNER, ME = "user-ada", "user-supervisor"


# ---- the class -> metric table ----
def test_every_row_of_the_table_names_a_canonical_metric_and_converts_right():
    table = hab.load_table()
    rows = []
    for domain, row in table.items():
        rows += [row] if "metric" in row else list(row.values())
    for row in rows:
        assert schema.is_metric(row["metric"]), row
        if row.get("writable"):
            assert schema.is_writable(row["metric"]), row

    def conv(eid, state, **attrs):
        m = hab.mapping_for(table, eid, attrs)
        assert isinstance(m, hab.Mapping), m
        return m.metric, m.convert(state)

    assert conv("sensor.t", "77", device_class="temperature", unit_of_measurement="°F") == ("environment.temperature", 25.0)
    assert conv("sensor.t", "300.15", device_class="temperature", unit_of_measurement="K") == ("environment.temperature", 27.0)
    assert conv("sensor.p", "1.5", device_class="power", unit_of_measurement="kW") == ("electrical.active_power", 1500.0)
    assert conv("sensor.e", "2.25", device_class="energy", unit_of_measurement="kWh") == ("electrical.energy", 2250.0)
    assert conv("sensor.pr", "101.3", device_class="pressure", unit_of_measurement="kPa") == ("environment.pressure", 1013.0)
    assert conv("sensor.pf", "95", device_class="power_factor", unit_of_measurement="%") == ("electrical.power_factor", 0.95)
    assert conv("sensor.f", "10", device_class="volume_flow_rate", unit_of_measurement="L/min") == ("flow.volumetric", 0.6)
    assert conv("binary_sensor.m", "on", device_class="motion") == ("environment.occupancy", 1)
    assert conv("binary_sensor.d", "on", device_class="door") == ("environment.contact", "open")
    assert conv("binary_sensor.l", "off", device_class="moisture") == ("environment.leak", False)
    assert conv("switch.s", "on") == ("device.relay", "on")
    assert conv("light.l", "off") == ("device.relay", "off")
    # what is not in the table says why, and is never guessed
    assert "not in the table" in hab.mapping_for(table, "sensor.x", {"device_class": "temperature", "unit_of_measurement": "°R"})
    assert "not in the table" in hab.mapping_for(table, "sensor.x", {"unit_of_measurement": "W"})
    assert "not sent" in hab.mapping_for(table, "climate.x", {})
    # converted values must fit the canonical metric
    for metric, value in [conv("sensor.t", "21.5", device_class="temperature", unit_of_measurement="°C"),
                          conv("binary_sensor.w", "off", device_class="window")]:
        schema.build_envelope(metric, value)


def test_a_metric_a_device_has_twice_gets_a_channel_per_entity():
    sw = hab.Mapping("device.relay", str, True)
    t = hab.Mapping("environment.temperature", float)
    ch = hab.assign_channels([("switch.kitchen_l1", sw), ("switch.kitchen_l2", sw), ("sensor.kitchen_temp", t)])
    assert ch == {"switch.kitchen_l1": "l1", "switch.kitchen_l2": "l2", "sensor.kitchen_temp": "main"}


# ---- a simulated Home Assistant ----
class FakeHA:
    """Home Assistant's WebSocket API, as much of it as the bridge uses."""

    def __init__(self):
        from websockets.sync.server import serve
        self.token = "ha-token"
        self.labels = [{"label_id": "microscale", "name": "Microscale"}, {"label_id": "garden", "name": "Garden"}]
        self.devices = {
            PLUG: {"id": PLUG, "name": "Plug", "name_by_user": "Freezer plug", "manufacturer": "Sonoff",
                   "model": "S26R2ZB", "labels": ["microscale"]},
            CLIMATE: {"id": CLIMATE, "name": "Office climate", "name_by_user": None, "manufacturer": "Aqara",
                      "model": "WSDCGQ11LM", "labels": []},
            GANG: {"id": GANG, "name": "Kitchen switch", "name_by_user": None, "manufacturer": "Tuya",
                   "model": "TS0002", "labels": ["microscale"]},
            UNLABELLED: {"id": UNLABELLED, "name": "Bedroom lamp", "name_by_user": None, "labels": []},
        }
        self.entities = [
            {"entity_id": "switch.freezer_plug", "device_id": PLUG, "labels": []},
            {"entity_id": "sensor.freezer_plug_power", "device_id": PLUG, "labels": []},
            {"entity_id": "sensor.freezer_plug_rssi", "device_id": PLUG, "labels": [], "entity_category": "diagnostic"},
            {"entity_id": "select.freezer_plug_power_on_behavior", "device_id": PLUG, "labels": [], "entity_category": "config"},
            # only the temperature entity of the climate sensor is labelled
            {"entity_id": "sensor.office_climate_temperature", "device_id": CLIMATE, "labels": ["microscale"]},
            {"entity_id": "sensor.office_climate_humidity", "device_id": CLIMATE, "labels": []},
            {"entity_id": "switch.kitchen_l1", "device_id": GANG, "labels": []},
            {"entity_id": "switch.kitchen_l2", "device_id": GANG, "labels": []},
            {"entity_id": "light.bedroom_lamp", "device_id": UNLABELLED, "labels": []},
            {"entity_id": "input_boolean.away_mode", "device_id": None, "labels": ["microscale"], "name": "Away mode"},
            {"entity_id": "sensor.tank_level", "device_id": None, "labels": ["microscale"]},
        ]
        st = lambda eid, s, **a: {"entity_id": eid, "state": s, "attributes": a,  # noqa: E731
                                  "last_updated": "2026-12-20T10:00:00+00:00", "context": {"id": "c0"}}
        self.states = {s["entity_id"]: s for s in [
            st("switch.freezer_plug", "on"),
            st("sensor.freezer_plug_power", "0.12", device_class="power", unit_of_measurement="kW"),
            st("sensor.freezer_plug_rssi", "-71", device_class="signal_strength", unit_of_measurement="dBm"),
            st("select.freezer_plug_power_on_behavior", "on"),
            st("sensor.office_climate_temperature", "71.6", device_class="temperature", unit_of_measurement="°F"),
            st("sensor.office_climate_humidity", "40", device_class="humidity", unit_of_measurement="%"),
            st("switch.kitchen_l1", "off"), st("switch.kitchen_l2", "off"),
            st("light.bedroom_lamp", "off"),
            st("input_boolean.away_mode", "off"),
            st("sensor.tank_level", "40", unit_of_measurement="%"),      # no device class: left out
        ]}
        self.subs: list[tuple] = []          # (ws, id, event_type)
        self.calls: list[dict] = []
        self.dead: set[str] = set()          # entities whose turn_on/off does nothing
        self._n = 0
        self._lock = threading.Lock()
        self.server = serve(self._handler, "127.0.0.1", 0)
        self.port = self.server.socket.getsockname()[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.port}/api/websocket"

    def _ctx(self, user=None):
        self._n += 1
        return {"id": f"ctx{self._n:04d}", "parent_id": None, "user_id": user}

    def _send(self, ws, msg):
        with self._lock:
            ws.send(json.dumps(msg))

    def _handler(self, ws):
        ws.send(json.dumps({"type": "auth_required", "ha_version": "2026.12.1"}))
        auth = json.loads(ws.recv())
        if auth.get("access_token") != self.token:
            ws.send(json.dumps({"type": "auth_invalid", "message": "Invalid access token"}))
            return
        ws.send(json.dumps({"type": "auth_ok", "ha_version": "2026.12.1"}))
        for raw in ws:
            m = json.loads(raw)
            mid, t = m["id"], m["type"]
            ok = lambda r=None: self._send(ws, {"id": mid, "type": "result", "success": True, "result": r})  # noqa: E731
            if t == "subscribe_events":
                self.subs.append((ws, mid, m["event_type"]))
                ok()
            elif t == "config/label_registry/list":
                ok(self.labels)
            elif t == "config/device_registry/list":
                ok(list(self.devices.values()))
            elif t == "config/entity_registry/list":
                ok(self.entities)
            elif t == "get_states":
                ok(list(self.states.values()))
            elif t == "auth/current_user":
                ok({"id": ME, "name": "Supervisor"})
            elif t == "config/auth/list":
                ok([{"id": OWNER, "name": "Ada", "username": "ada"}, {"id": ME, "name": "Supervisor"}])
            elif t == "call_service":
                self.calls.append(m)
                ctx = self._ctx(ME)
                ok({"context": ctx})
                eid = m["target"]["entity_id"]
                if eid not in self.dead:
                    self.set_state(eid, "on" if m["service"] == "turn_on" else "off", ctx)
            elif t == "config/device_registry/update":
                d = self.devices[m["device_id"]]
                d["name_by_user"] = m["name_by_user"]
                ok(d)
                self.fire("device_registry_updated", {"action": "update", "device_id": d["id"]})
            else:
                self._send(ws, {"id": mid, "type": "result", "success": False,
                                "error": {"code": "unknown_command", "message": t}})

    def fire(self, event_type, data, ctx=None):
        for ws, sid, et in list(self.subs):
            if et == event_type:
                try:
                    self._send(ws, {"id": sid, "type": "event", "event": {
                        "event_type": event_type, "data": data, "context": ctx or self._ctx()}})
                except Exception:  # noqa: BLE001 — a closed client
                    pass

    def set_state(self, eid, state, ctx=None):
        old = self.states[eid]
        new = {**old, "state": state, "context": ctx or self._ctx(),
               "last_updated": "2026-12-20T10:05:00+00:00"}
        self.states[eid] = new
        self.fire("state_changed", {"entity_id": eid, "old_state": old, "new_state": new}, new["context"])

    def stop(self):
        self.server.shutdown()


@pytest.fixture
def rig(client, broker, observer):  # noqa: F811
    site = f"forge-{uuid.uuid4().hex[:6]}"
    r = client.post("/keys", json={"site": site, "device": "hub-01", "role": "hub"}, headers=AUTH)
    assert r.status_code == 201, r.text
    ha = FakeHA()
    cfg = {"hub": {"api": API, "key": r.json()["key"]}, "broker": {"host": "localhost", "port": 1883},
           "home_assistant": {"url": ha.url, "token": ha.token}}
    b = hab.HomeAssistantBridge(cfg, http=_http(client))
    obs = observer(f"ms/{site}/#")
    b.start()
    assert wait_for(lambda: (b.tick(), all(b.hub.covers(c) for c in b.children))[1] and len(b.children) == 4)
    time.sleep(1.0)                 # reconnected with the token that covers them
    b.tick()
    assert wait_for(lambda: len(b._announced) == 4)
    yield {"b": b, "ha": ha, "site": site, "obs": obs, "api": client}
    b._client.loop_stop()
    b._client.disconnect()
    b.ha.close()
    ha.stop()


def _child(b, device_id):
    return hab.child_for_address(device_id)


def test_labelled_devices_and_entities_become_the_hubs_children_and_nothing_else(rig):
    b, site, obs = rig["b"], rig["site"], rig["obs"]
    plug, climate, gang = _child(b, PLUG), _child(b, CLIMATE), _child(b, GANG)
    assert plug == "ha-d2e1f0"
    listed = {c["child"]: c for c in rig["api"].get(f"/hubs/{site}/hub-01/children", headers=AUTH).json()}
    away = next(c for c in b.children if c not in (plug, climate, gang))
    assert set(listed) == {plug, climate, gang, away}            # not the lamp, not the tank level
    assert listed[plug]["radio"] == "ha" and listed[plug]["name"] == "Freezer plug"
    assert listed[plug]["model"] == "Sonoff S26R2ZB"
    assert listed[away]["name"] == "Away mode"
    assert "sensor.tank_level" in b.skipped                     # labelled, but no device class

    t = f"ms/{site}/{plug}"
    assert wait_for(lambda: obs.env(f"{t}/main/electrical.active_power"))
    assert obs.env(f"{t}/main/electrical.active_power")["v"] == 120.0      # kW -> W
    assert obs.env(f"{t}/main/device.relay")["v"] == "on"
    assert obs.env(f"{t}/main/device.rssi")["v"] == -71.0                  # diagnostic entities go
    meta = obs.env(f"{t}/$meta")
    assert meta["radio"] == "ha" and meta["via"] == "hub-01" and meta["name"] == "Freezer plug"
    assert meta["channels"] == [{"id": "main", "points": ["device.relay", "device.rssi", "electrical.active_power"]}]
    # a labelled entity alone: the device's other entities stay home
    c = f"ms/{site}/{climate}"
    assert wait_for(lambda: obs.env(f"{c}/main/environment.temperature"))
    assert obs.env(f"{c}/main/environment.temperature")["v"] == 22.0       # 71.6 °F
    assert obs.env(f"{c}/main/environment.humidity") is None
    # the 2-gang switch: a channel per gang
    g = f"ms/{site}/{gang}"
    assert wait_for(lambda: obs.env(f"{g}/$meta"))
    assert [ch["id"] for ch in obs.env(f"{g}/$meta")["channels"]] == ["l1", "l2"]

    # a reading changing in HA arrives at once
    rig["ha"].set_state("sensor.freezer_plug_power", "0.095")
    assert wait_for(lambda: obs.env(f"{t}/main/electrical.active_power")["v"] == 95.0)


def test_a_command_switches_the_entity_and_is_acked_when_ha_reports_it(rig):
    b, ha, obs, site = rig["b"], rig["ha"], rig["obs"], rig["site"]
    g = f"ms/{site}/{_child(b, GANG)}"
    obs.publish(f"{g}/l2/device.relay/cmd", json.dumps({"v": "on", "id": "c-1", "by": "dashboard:ada"}), qos=1)
    assert wait_for(lambda: obs.env(f"{g}/l2/device.relay/ack"))
    assert obs.env(f"{g}/l2/device.relay/ack")["ok"] is True
    assert ha.calls[-1]["domain"] == "switch" and ha.calls[-1]["service"] == "turn_on"
    assert ha.calls[-1]["target"] == {"entity_id": "switch.kitchen_l2"}
    assert obs.env(f"{g}/l2/device.relay")["v"] == "on" and obs.env(f"{g}/l2/device.relay")["cid"] == "c-1"
    assert obs.env(f"{g}/l2/device.relay/hold") is None         # our own call is not a person's hold
    assert ha.states["switch.kitchen_l1"]["state"] == "off"


def test_a_command_ha_never_carries_out_is_acked_unreachable(rig):
    b, ha, obs, site = rig["b"], rig["ha"], rig["obs"], rig["site"]
    g = f"ms/{site}/{_child(b, GANG)}"
    ha.dead.add("switch.kitchen_l1")
    clock = [time.time()]
    b._clock = lambda: clock[0]
    obs.publish(f"{g}/l1/device.relay/cmd", json.dumps({"v": "on", "id": "c-2"}), qos=1)
    assert wait_for(lambda: b._ours)
    clock[0] += hab.COMMAND_TIMEOUT_S + 1
    b.tick()
    assert wait_for(lambda: obs.env(f"{g}/l1/device.relay/ack"))
    assert obs.env(f"{g}/l1/device.relay/ack") == {**obs.env(f"{g}/l1/device.relay/ack"), "ok": False, "err": "unreachable"}


def test_commands_ha_cannot_take_are_refused_at_once(rig):
    b, ha, obs, site = rig["b"], rig["ha"], rig["obs"], rig["site"]
    t = f"ms/{site}/{_child(b, PLUG)}"
    obs.publish(f"{t}/main/electrical.active_power/cmd", json.dumps({"v": 5, "id": "c-3"}), qos=1)
    obs.publish(f"{t}/main/device.relay/cmd", json.dumps({"v": "maybe", "id": "c-4"}), qos=1)
    assert wait_for(lambda: obs.env(f"{t}/main/electrical.active_power/ack") and obs.env(f"{t}/main/device.relay/ack"))
    assert obs.env(f"{t}/main/electrical.active_power/ack")["err"] == "not_writable"
    assert obs.env(f"{t}/main/device.relay/ack")["err"] == "out_of_range"
    assert ha.calls == []


def test_a_person_switching_in_home_assistant_is_a_one_hour_hold(rig):
    b, ha, obs, site = rig["b"], rig["ha"], rig["obs"], rig["site"]
    t = f"ms/{site}/{_child(b, PLUG)}"
    before = time.time() * 1000
    ha.set_state("switch.freezer_plug", "off", {"id": "u1", "parent_id": None, "user_id": OWNER})
    assert wait_for(lambda: obs.env(f"{t}/main/device.relay/hold"))
    hold = obs.env(f"{t}/main/device.relay/hold")
    assert hold["v"] == "off" and hold["by"] == "home-assistant:Ada" and hold["prio"] == 90
    assert 59 * 60_000 <= hold["until"] - before <= 61 * 60_000
    assert obs.env(f"{t}/main/device.relay")["v"] == "off"
    # a wall switch or an automation carries no user: a reading, not a hold
    obs.seen.pop(f"{t}/main/device.relay/hold")
    ha.set_state("switch.freezer_plug", "on", {"id": "a1", "parent_id": "p", "user_id": None})
    assert wait_for(lambda: obs.env(f"{t}/main/device.relay")["v"] == "on")
    time.sleep(0.3)
    assert obs.env(f"{t}/main/device.relay/hold") is None


def test_naming_a_child_renames_the_device_in_home_assistant(rig):
    b, ha, obs, site = rig["b"], rig["ha"], rig["obs"], rig["site"]
    gang = _child(b, GANG)
    obs.publish(f"ms/{site}/{gang}/main/device.name/cmd", json.dumps({"v": "Kitchen lights"}), qos=1)
    assert wait_for(lambda: ha.devices[GANG]["name_by_user"] == "Kitchen lights")
    assert wait_for(lambda: (b.tick(), (obs.env(f"ms/{site}/{gang}/$meta") or {}).get("name") == "Kitchen lights")[1])
    listed = {c["child"]: c for c in rig["api"].get(f"/hubs/{site}/hub-01/children", headers=AUTH).json()}
    assert listed[gang]["name"] == "Kitchen lights"


def test_a_label_added_later_brings_the_device_in_and_unavailable_marks_it_offline(rig):
    b, ha, obs, site = rig["b"], rig["ha"], rig["obs"], rig["site"]
    lamp = _child(b, UNLABELLED)
    ha.devices[UNLABELLED]["labels"] = ["microscale"]
    ha.fire("device_registry_updated", {"action": "update", "device_id": UNLABELLED})
    assert wait_for(lambda: (b.tick(), obs.env(f"ms/{site}/{lamp}/main/device.relay"))[1], timeout=10)
    assert obs.env(f"ms/{site}/{lamp}/main/device.relay")["v"] == "off"
    ha.set_state("light.bedroom_lamp", "unavailable")
    assert wait_for(lambda: obs.seen.get(f"ms/{site}/{lamp}/$online") == "false")
    # taking the label off stops it
    ha.devices[UNLABELLED]["labels"] = []
    ha.fire("device_registry_updated", {"action": "update", "device_id": UNLABELLED})
    assert wait_for(lambda: (b.tick(), lamp not in b.children)[1])


def test_the_addon_options_become_a_bridge_config(monkeypatch):
    monkeypatch.setenv("SUPERVISOR_TOKEN", "sup")
    cfg = hab.config_from_addon({"hub_key": "k", "label": "Shop", "hold_minutes": 30})
    assert cfg["home_assistant"] == {"url": "ws://supervisor/core/websocket", "token": "sup"}
    assert cfg["hub"] == {"api": "https://iot.microscale.net/api", "key": "k"}
    assert cfg["broker"]["url"] == "wss://iot.microscale.net/mqtt" and cfg["label"] == "Shop"
    assert cfg["hold_minutes"] == 30


def test_a_wrong_home_assistant_token_is_refused_plainly():
    ha = FakeHA()
    try:
        conn = hab.HaConnection(ha.url, "nope", lambda e: None)
        with pytest.raises(hab.HaError, match="refused the token"):
            conn.connect()
    finally:
        ha.stop()


def test_the_addon_manifest_matches_the_bridge():
    from pathlib import Path
    root = Path(hab.__file__).resolve().parent.parent / "deploy" / "ha-addon" / "microscale_iot_core"
    manifest = yaml.safe_load((root / "config.yaml").read_text())
    assert manifest["homeassistant_api"] is True and not manifest.get("hassio_api") and not manifest.get("host_network")
    assert set(manifest["options"]) <= {"hub_key", "api", "broker", "label", "hold_minutes"}
    assert manifest["schema"]["hub_key"] == "password"
