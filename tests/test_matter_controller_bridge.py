"""The Matter controller bridge (adapters/matter_controller_bridge.py) on a hub key: a simulated
matter.js Matter server speaking its real WebSocket API (docs/websockets_api.md of
matter-js/matterjs-server) -> canonical topics, commands -> Matter OnOff, pairing by code,
against the REAL provisioning API and a live broker (as tests/test_home_assistant_bridge.py)."""
import json
import threading
import time
import uuid

import pytest

from conftest import wait_for
from iotcore import schema
from test_device_keys import AUTH, client, dsn  # noqa: F401 — fixtures: the API on Postgres
from test_zigbee2mqtt_hub import API, _http

from adapters import matter_controller_bridge as mcb

PLUG_TYPE, CONTACT_TYPE, LEAK_TYPE, TEMP_TYPE, BRIDGED_TYPE = 0x010A, 0x0015, 0x0043, 0x0302, 0x0013
DATASET = "0e080000000000010000000300000f35060004001fffe0"


def _dt(*types):
    return [{"deviceType": t, "revision": 1} for t in types]


def plug_node():
    """An Eve Energy-like plug on Thread: on/off, power and energy."""
    return {"node_id": 5, "available": True, "is_bridge": False, "endpoint_parents": {"1": 0},
            "attributes": {
                "0/49/65532": 2, "0/40/1": "Eve Systems", "0/40/3": "Eve Energy", "0/40/5": "",
                "0/40/18": "EVE-ENERGY-0001", "0/29/0": _dt(0x0016),
                "1/29/0": _dt(PLUG_TYPE), "1/6/0": True, "1/144/8": 120500, "1/144/4": 230100,
                "1/145/1": {"energy": 2500000, "startTimestamp": None}}}


def gang_node():
    """A 2-gang wall switch on Wi-Fi, already labelled by its maker's app."""
    return {"node_id": 6, "available": True, "is_bridge": False, "endpoint_parents": {"1": 0, "2": 0},
            "attributes": {
                "0/49/65532": 1, "0/40/1": "Tapo", "0/40/3": "S505D", "0/40/5": "Hall switch",
                "0/40/15": "SN-6", "1/29/0": _dt(0x0103), "2/29/0": _dt(0x0103),
                "1/6/0": False, "2/6/0": False}}


def bridge_node():
    """A Matter bridge (an Aqara hub) with a door sensor and an unreachable temperature sensor."""
    return {"node_id": 7, "available": True, "is_bridge": True, "endpoint_parents": {"1": 0, "2": 1, "3": 1},
            "attributes": {
                "0/49/65532": 4, "0/40/1": "Aqara", "0/40/3": "Hub M3", "0/40/18": "AQ-HUB",
                "1/29/0": _dt(0x000E),
                "2/29/0": _dt(BRIDGED_TYPE, CONTACT_TYPE), "2/57/1": "Aqara", "2/57/3": "Door sensor P2",
                "2/57/5": "Front door", "2/57/17": True, "2/57/18": "AQ-DOOR-1", "2/69/0": True, "2/47/12": 180,
                "3/29/0": _dt(BRIDGED_TYPE, TEMP_TYPE), "3/57/3": "Temperature sensor", "3/57/17": False,
                "3/57/18": "AQ-TEMP-1", "3/1026/0": 2150}}


def blank_node():
    """Nothing the table knows (a Matter speaker, say): no child."""
    return {"node_id": 8, "available": True, "attributes": {"0/40/1": "Acme", "0/40/3": "Speaker"}}


def new_sensor_node(node_id):
    return {"node_id": node_id, "available": True, "endpoint_parents": {"1": 0},
            "attributes": {"0/49/65532": 2, "0/40/1": "Forge", "0/40/3": "C6 climate", "0/40/18": f"FORGE-{node_id}",
                           "1/29/0": _dt(TEMP_TYPE), "1/1026/0": 2360, "1/1029/0": 4150}}


# ---- the table ----
def test_every_row_of_the_table_names_a_canonical_metric_and_converts_right():
    table = mcb.load_table()
    for rows in table.values():
        for row in rows:
            assert schema.is_metric(row["metric"]), row
            if row.get("writable"):
                assert schema.is_writable(row["metric"]), row

    def conv(ca, raw, types=()):
        m = mcb.mapping_for(table, ca, set(types))
        assert m is not None, ca
        v = m.convert(raw)
        schema.build_envelope(m.metric, v)              # fits the canonical metric
        return m.metric, v

    assert conv("1026/0", 2150) == ("environment.temperature", 21.5)
    assert conv("1029/0", 4150) == ("environment.humidity", 41.5)
    assert conv("1027/0", 1013) == ("environment.pressure", 1013.0)
    assert conv("1024/0", 20001) == ("environment.illuminance", 100.0)      # 10000·log10(100) + 1
    assert conv("1030/0", 1) == ("environment.occupancy", 1)
    assert conv("1030/0", 2) == ("environment.occupancy", 0)                 # bit 1 is not "occupied"
    assert conv("47/12", 181) == ("device.battery", 90.5)
    assert conv("144/8", 120500) == ("electrical.active_power", 120.5)
    assert conv("144/14", 50000) == ("electrical.frequency", 50.0)
    assert conv("145/1", {"energy": 2500000}) == ("electrical.energy", 2500.0)
    assert conv("6/0", True) == ("device.relay", "on")
    # BooleanState means what the device type says
    assert conv("69/0", True, [CONTACT_TYPE]) == ("environment.contact", "closed")
    assert conv("69/0", False, [CONTACT_TYPE]) == ("environment.contact", "open")
    assert conv("69/0", True, [LEAK_TYPE]) == ("environment.leak", True)
    assert mcb.mapping_for(table, "69/0", set()) is None
    assert mcb.mapping_for(table, "8/0", set()) is None                      # no dimming


def test_pairing_codes_are_checked_before_the_server_is_asked():
    assert mcb.normalise_code("3497-011-2332") == "34970112332"
    assert mcb.normalise_code(" 749701123365521327694 ") == "749701123365521327694"
    assert mcb.normalise_code("MT:Y.K90AFN00KA0648G00") == "MT:Y.K90AFN00KA0648G00"
    for bad in ("", "1234", "MT:", "hello world", None, "3497011233"):
        assert mcb.normalise_code(bad) is None, bad


def test_a_node_is_one_child_and_a_bridge_one_child_per_device_behind_it():
    table = mcb.load_table()
    (plug,) = mcb.children_of(table, plug_node())
    assert plug.child.startswith("th-") and plug.radio == "thread" and plug.address == "EVE-ENERGY-0001"
    assert plug.model == "Eve Systems Eve Energy" and plug.label is None
    assert plug.channels() == [{"id": "main", "points": ["device.relay", "electrical.active_power",
                                                          "electrical.energy", "electrical.voltage"]}]
    (gang,) = mcb.children_of(table, gang_node())
    assert gang.child.startswith("mt-") and gang.radio == "matter" and gang.label == "Hall switch"
    assert gang.address == "Tapo:p:SN-6"
    assert gang.channels() == [{"id": "ep1", "points": ["device.relay"]}, {"id": "ep2", "points": ["device.relay"]}]
    door, temp = mcb.children_of(table, bridge_node())
    assert door.address == "AQ-DOOR-1" and door.root == 2 and door.label == "Front door" and door.online
    assert door.model == "Aqara Door sensor P2" and door.label_path == "2/57/5"
    assert door.channels() == [{"id": "main", "points": ["device.battery", "environment.contact"]}]
    assert temp.address == "AQ-TEMP-1" and temp.online is False                # Reachable false
    assert mcb.children_of(table, blank_node()) == []
    # the same device always gets the same id
    assert mcb.children_of(table, plug_node())[0].child == plug.child


# ---- a simulated matter.js Matter server ----
class FakeMatterServer:
    def __init__(self, nodes):
        from websockets.sync.server import serve
        self.nodes = {n["node_id"]: n for n in nodes}
        self.info = {"fabric_id": 1, "compressed_fabric_id": 99, "schema_version": 15,
                     "min_supported_schema_version": 11, "sdk_version": "matter-server/1.1.7 (fake)",
                     "wifi_credentials_set": False, "thread_credentials_set": False, "bluetooth_enabled": False}
        self.calls: list[dict] = []
        self.silent: set[int] = set()        # nodes that take a command but never report it
        self.unreachable: set[int] = set()   # nodes the server cannot reach
        self.codes = {"34970112332": 20}     # code -> node id it commissions
        self.listeners: list = []
        self._lock = threading.Lock()
        self.server = serve(self._handler, "127.0.0.1", 0)
        self.port = self.server.socket.getsockname()[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.port}/ws"

    def _send(self, ws, msg):
        with self._lock:
            ws.send(json.dumps(msg))

    def event(self, name, data):
        for ws in list(self.listeners):
            try:
                self._send(ws, {"event": name, "data": data})
            except Exception:  # noqa: BLE001 — a closed client
                self.listeners.remove(ws)

    def set_attr(self, node_id, path, value):
        self.nodes[node_id]["attributes"][path] = value
        self.event("attribute_updated", [node_id, path, value])

    def _handler(self, ws):
        self._send(ws, self.info)
        for raw in ws:
            m = json.loads(raw)
            mid, cmd, args = m["message_id"], m["command"], m.get("args") or {}
            self.calls.append(m)
            ok = lambda r=None: self._send(ws, {"message_id": mid, "result": r})  # noqa: E731

            def err(code, details, reason=None):
                msg = {"message_id": mid, "error_code": code, "details": details}
                if reason:
                    msg["reason"] = reason
                self._send(ws, msg)

            if cmd == "start_listening":
                ok(list(self.nodes.values()))
                self.listeners.append(ws)
            elif cmd == "set_thread_dataset":
                self.info["thread_credentials_set"] = True
                ok()
            elif cmd == "set_wifi_credentials":
                self.info["wifi_credentials_set"] = True
                ok()
            elif cmd == "device_command":
                nid = args["node_id"]
                if nid in self.unreachable:
                    err(4, f"Node {nid} is not resolving")
                    continue
                ok(None)
                if nid not in self.silent and args["cluster_id"] == 6:
                    self.set_attr(nid, f"{args['endpoint_id']}/6/0", args["command_name"] == "on")
            elif cmd == "write_attribute":
                nid, path = args["node_id"], args["attribute_path"]
                ep, cl, at = map(int, path.split("/"))
                ok([{"Path": {"EndpointId": ep, "ClusterId": cl, "AttributeId": at}, "Status": 0}])
                self.set_attr(nid, path, args["value"])
            elif cmd == "commission_with_code":
                code = args["code"]
                if code == "11111111111":
                    err(1, "Commissioning failed", "passcode-mismatch")
                elif code == "33333333333":
                    err(1, "This device uses a test/development certificate", "attestation-rejected")
                elif code not in self.codes:
                    err(1, "No device found", "not-discovered")
                elif not self.info["thread_credentials_set"]:
                    err(1, "No Thread credentials", "other")
                else:
                    node = new_sensor_node(self.codes[code])
                    self.nodes[node["node_id"]] = node
                    self.event("node_added", node)
                    ok(node)
            else:
                err(9, f"unknown command {cmd}")

    def stop(self):
        self.server.shutdown()


@pytest.fixture
def rig(client, broker, observer, tmp_path):  # noqa: F811
    site = f"forge-{uuid.uuid4().hex[:6]}"
    r = client.post("/keys", json={"site": site, "device": "hub-01", "role": "hub"}, headers=AUTH)
    assert r.status_code == 201, r.text
    ms = FakeMatterServer([plug_node(), gang_node(), bridge_node(), blank_node()])
    cfg = {"hub": {"api": API, "key": r.json()["key"]}, "broker": {"host": "localhost", "port": 1883},
           "matter_server": ms.url, "thread": {"dataset": DATASET}, "names_file": str(tmp_path / "names.json")}
    b = mcb.MatterControllerBridge(cfg, http=_http(client))
    obs = observer(f"ms/{site}/#")
    b.start()
    assert wait_for(lambda: (b.tick(), all(b.hub.covers(c) for c in b.children))[1] and len(b.children) == 4)
    time.sleep(1.0)                 # reconnected with the token that covers them
    b.tick()
    assert wait_for(lambda: len(b._announced) == 4)
    ids = {c.address: c.child for c in b.children.values()}
    yield {"b": b, "ms": ms, "site": site, "obs": obs, "api": client, "ids": ids, "tmp": tmp_path}
    b._client.loop_stop()
    b._client.disconnect()
    b.matter.close()
    ms.stop()


def test_matter_devices_become_the_hubs_children_with_their_readings(rig):
    b, site, obs, ids, ms = rig["b"], rig["site"], rig["obs"], rig["ids"], rig["ms"]
    plug, gang, door, temp = (ids[a] for a in ("EVE-ENERGY-0001", "Tapo:p:SN-6", "AQ-DOOR-1", "AQ-TEMP-1"))
    listed = {c["child"]: c for c in rig["api"].get(f"/hubs/{site}/hub-01/children", headers=AUTH).json()}
    assert set(listed) == {plug, gang, door, temp}                     # not the speaker
    assert listed[plug]["radio"] == "thread" and listed[plug]["model"] == "Eve Systems Eve Energy"
    assert listed[gang]["radio"] == "matter" and listed[gang]["name"] == "Hall switch"
    assert listed[door]["name"] == "Front door"
    # the hub gave the server its Thread network
    assert any(c["command"] == "set_thread_dataset" and c["args"]["dataset"] == DATASET for c in ms.calls)

    t = f"ms/{site}/{plug}"
    assert wait_for(lambda: obs.env(f"{t}/main/electrical.energy"))
    assert obs.env(f"{t}/main/electrical.active_power")["v"] == 120.5
    assert obs.env(f"{t}/main/electrical.voltage")["v"] == 230.1
    assert obs.env(f"{t}/main/electrical.energy")["v"] == 2500.0
    assert obs.env(f"{t}/main/device.relay")["v"] == "on"
    meta = obs.env(f"{t}/$meta")
    assert meta["radio"] == "thread" and meta["via"] == "hub-01" and meta["address"] == "EVE-ENERGY-0001"
    d = f"ms/{site}/{door}"
    assert wait_for(lambda: obs.env(f"{d}/main/environment.contact"))
    assert obs.env(f"{d}/main/environment.contact")["v"] == "closed"
    assert obs.env(f"{d}/main/device.battery")["v"] == 90.0
    assert obs.seen.get(f"ms/{site}/{temp}/$online") == "false"
    assert obs.env(f"ms/{site}/{temp}/main/environment.temperature")["v"] == 21.5     # its last reading

    # a reading changing on the device arrives at once
    ms.set_attr(5, "1/144/8", 95000)
    assert wait_for(lambda: obs.env(f"{t}/main/electrical.active_power")["v"] == 95.0)
    ms.set_attr(7, "2/69/0", False)
    assert wait_for(lambda: obs.env(f"{d}/main/environment.contact")["v"] == "open")
    # the bridge's sensor coming back in range
    ms.set_attr(7, "3/57/17", True)
    assert wait_for(lambda: obs.seen.get(f"ms/{site}/{temp}/$online") == "true")


def test_a_command_switches_the_device_and_is_acked_when_it_reports(rig):
    b, ms, obs, site, ids = rig["b"], rig["ms"], rig["obs"], rig["site"], rig["ids"]
    g = f"ms/{site}/{ids['Tapo:p:SN-6']}"
    obs.publish(f"{g}/ep2/device.relay/cmd", json.dumps({"v": "on", "id": "c-1", "by": "dashboard:ada"}), qos=1)
    assert wait_for(lambda: obs.env(f"{g}/ep2/device.relay/ack"))
    assert obs.env(f"{g}/ep2/device.relay/ack")["ok"] is True
    call = next(c for c in ms.calls if c["command"] == "device_command")
    assert call["args"] == {"node_id": 6, "endpoint_id": 2, "cluster_id": 6, "command_name": "on", "payload": {}}
    assert obs.env(f"{g}/ep2/device.relay")["v"] == "on" and obs.env(f"{g}/ep2/device.relay")["cid"] == "c-1"
    assert ms.nodes[6]["attributes"]["1/6/0"] is False
    assert obs.env(f"{g}/ep2/device.relay/hold") is None


def test_a_device_that_never_reports_or_cannot_be_reached_is_acked_unreachable(rig):
    b, ms, obs, site, ids = rig["b"], rig["ms"], rig["obs"], rig["site"], rig["ids"]
    t = f"ms/{site}/{ids['EVE-ENERGY-0001']}"
    ms.silent.add(5)
    clock = [time.time()]
    b._clock = lambda: clock[0]
    obs.publish(f"{t}/main/device.relay/cmd", json.dumps({"v": "off", "id": "c-2"}), qos=1)
    assert wait_for(lambda: any(c["command"] == "device_command" for c in ms.calls) and b._pending)
    clock[0] += mcb.COMMAND_TIMEOUT_S + 1
    b.tick()
    assert wait_for(lambda: obs.env(f"{t}/main/device.relay/ack"))
    assert obs.env(f"{t}/main/device.relay/ack")["err"] == "unreachable"
    # the server cannot find it on the mesh: unreachable at once
    obs.seen.pop(f"{t}/main/device.relay/ack")
    ms.unreachable.add(5)
    obs.publish(f"{t}/main/device.relay/cmd", json.dumps({"v": "off", "id": "c-3"}), qos=1)
    assert wait_for(lambda: obs.env(f"{t}/main/device.relay/ack"))
    assert obs.env(f"{t}/main/device.relay/ack")["err"] == "unreachable"
    assert not b._pending


def test_commands_a_matter_device_cannot_take_are_refused_at_once(rig):
    b, ms, obs, site, ids = rig["b"], rig["ms"], rig["obs"], rig["site"], rig["ids"]
    t = f"ms/{site}/{ids['EVE-ENERGY-0001']}"
    obs.publish(f"{t}/main/electrical.active_power/cmd", json.dumps({"v": 5, "id": "c-4"}), qos=1)
    obs.publish(f"{t}/main/device.relay/cmd", json.dumps({"v": "dim", "id": "c-5"}), qos=1)
    assert wait_for(lambda: obs.env(f"{t}/main/electrical.active_power/ack") and obs.env(f"{t}/main/device.relay/ack"))
    assert obs.env(f"{t}/main/electrical.active_power/ack")["err"] == "not_writable"
    assert obs.env(f"{t}/main/device.relay/ack")["err"] == "out_of_range"
    assert not any(c["command"] == "device_command" for c in ms.calls)


def test_naming_a_child_writes_its_matter_label_and_saves_the_name(rig):
    b, ms, obs, site, ids = rig["b"], rig["ms"], rig["obs"], rig["site"], rig["ids"]
    plug, door = ids["EVE-ENERGY-0001"], ids["AQ-DOOR-1"]
    long = "Chest freezer in the back store room"                   # 36 chars, NodeLabel keeps 32
    obs.publish(f"ms/{site}/{plug}/main/device.name/cmd", json.dumps({"v": long}), qos=1)
    assert wait_for(lambda: ms.nodes[5]["attributes"]["0/40/5"] == long[:32].strip())
    assert wait_for(lambda: (b.tick(), (obs.env(f"ms/{site}/{plug}/$meta") or {}).get("name") == long)[1])
    listed = {c["child"]: c for c in rig["api"].get(f"/hubs/{site}/hub-01/children", headers=AUTH).json()}
    assert listed[plug]["name"] == long
    assert json.loads((rig["tmp"] / "names.json").read_text())[plug] == long
    # a device behind a Matter bridge: its bridged label
    obs.publish(f"ms/{site}/{door}/main/device.name/cmd", json.dumps("Back door"), qos=1)
    assert wait_for(lambda: ms.nodes[7]["attributes"]["2/57/5"] == "Back door")


def test_pairing_by_code_brings_the_device_in(rig):
    b, ms, obs, site = rig["b"], rig["ms"], rig["obs"], rig["site"]
    pair = f"ms/{site}/hub-01/main/hub.pair_code"
    obs.publish(f"{pair}/cmd", json.dumps({"v": "3497-011-2332", "id": "p-1", "by": "dashboard:ada"}), qos=1)
    assert wait_for(lambda: obs.env(f"{pair}/ack"), timeout=10)
    assert obs.env(f"{pair}/ack")["ok"] is True
    call = next(c for c in ms.calls if c["command"] == "commission_with_code")
    assert call["args"]["code"] == "34970112332" and call["args"]["network_only"] is True   # no Bluetooth
    new = next(c for c in b.children.values() if c.address == "FORGE-20")
    assert new.radio == "thread" and new.child.startswith("th-")
    assert wait_for(lambda: (b.tick(), b.hub.covers(new.child))[1])
    time.sleep(1.0)
    b.tick()
    t = f"ms/{site}/{new.child}"
    assert wait_for(lambda: (b.tick(), obs.env(f"{t}/main/environment.humidity"))[1])
    assert obs.env(f"{t}/main/environment.temperature")["v"] == 23.6
    assert obs.env(f"{t}/$meta")["model"] == "Forge C6 climate"


def test_pairing_codes_that_fail_say_why(rig):
    ms, obs, site = rig["ms"], rig["obs"], rig["site"]
    pair = f"ms/{site}/hub-01/main/hub.pair_code"
    for code, cid, err in (("12-34", "p-2", "invalid_code"), ("11111111111", "p-3", "wrong_code"),
                           ("22222222222", "p-4", "not_found"), ("33333333333", "p-5", "untrusted")):
        obs.seen.pop(f"{pair}/ack", None)
        obs.publish(f"{pair}/cmd", json.dumps({"v": code, "id": cid}), qos=1)
        assert wait_for(lambda: (obs.env(f"{pair}/ack") or {}).get("id") == cid), code
        assert obs.env(f"{pair}/ack")["ok"] is False and obs.env(f"{pair}/ack")["err"] == err, code
    assert not any(c["command"] == "commission_with_code" and c["args"]["code"] == "1234" for c in ms.calls)


def test_a_removed_node_goes_offline(rig):
    b, ms, obs, site, ids = rig["b"], rig["ms"], rig["obs"], rig["site"], rig["ids"]
    gang = ids["Tapo:p:SN-6"]
    del ms.nodes[6]
    ms.event("node_removed", 6)
    assert wait_for(lambda: gang not in b.children)
    assert wait_for(lambda: obs.seen.get(f"ms/{site}/{gang}/$online") == "false")
