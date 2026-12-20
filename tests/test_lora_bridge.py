"""The LoRa link bridge (adapters/lora_bridge.py) on a hub key: frames from a fake modem ->
canonical topics, commands -> the node's receive window, against the REAL provisioning API
(as tests/test_zigbee2mqtt_hub.py) and a live broker."""
import json
import os
import stat
import time
import uuid

import pytest

from conftest import wait_for
from iotcore import lora
from iotcore.lora import DOWN, UP, NodeKeys, Reading
from test_device_keys import AUTH, client, dsn  # noqa: F401 — fixtures: the API on Postgres
from test_zigbee2mqtt_hub import API, _http

T = lora.ID_OF["environment.temperature"]
RELAY = lora.ID_OF["device.relay"]


class FakeModem:
    def __init__(self):
        self.sent: list[tuple[bytes, lora.RadioParams, int]] = []
        self.on_frame = None

    def start(self, on_frame, up):
        self.on_frame, self.up = on_frame, up

    def send(self, raw, params, at_us):
        self.sent.append((raw, params, at_us))


class Node:
    """A LoRa node as its firmware behaves: counts its frames, encrypts with its key."""
    def __init__(self, nid, key):
        self.nid, self.keys, self.seq = nid, NodeKeys.from_root(key), 0

    def frame(self, readings, listening=False, seq=None):
        self.seq = self.seq + 1 if seq is None else seq
        return lora.encode(UP, self.nid, self.seq, self.keys, readings, listening=listening)


@pytest.fixture
def rig(client, broker, observer, tmp_path):  # noqa: F811
    from adapters import lora_bridge
    site = f"forge-{uuid.uuid4().hex[:6]}"
    r = client.post("/keys", json={"site": site, "device": "hub-01", "role": "hub"}, headers=AUTH)
    assert r.status_code == 201, r.text
    cfg = tmp_path / "lora.yaml"
    cfg.write_text(f"hub: {{ api: {API}, key: {r.json()['key']} }}\nradio: {{ port: none }}\n")
    nid, key = lora_bridge.add_node(tmp_path / "lora-nodes.yaml", model="forge-weather",
                                    channels=["main", "dht22", "relay_1"], name=None)
    modem = FakeModem()
    clock = [1000.0]
    b = lora_bridge.LoraBridge(cfg, http=_http(client), radio=modem, clock=lambda: clock[0])
    obs = observer(f"ms/{site}/#")
    b.start()
    node = Node(nid, key)
    child = "lora-" + f"{nid:08x}"[-6:]
    assert wait_for(lambda: (b.tick(), b.hub.covers(child))[1])
    time.sleep(1.0)                 # reconnected with the token that covers it
    yield {"b": b, "site": site, "obs": obs, "modem": modem, "node": node, "child": child,
           "api": client, "cfg": cfg, "clock": clock, "tmp": tmp_path}
    b._client.loop_stop()
    b._client.disconnect()


def test_a_node_registers_and_its_readings_reach_canonical_topics(rig):
    b, obs, modem, node, site, child = rig["b"], rig["obs"], rig["modem"], rig["node"], rig["site"], rig["child"]
    listed = {c["child"]: c for c in rig["api"].get(f"/hubs/{site}/hub-01/children", headers=AUTH).json()}
    assert listed[child]["radio"] == "lora" and listed[child]["model"] == "forge-weather"
    assert listed[child]["address"] == f"0x{node.nid:08x}"

    modem.on_frame(node.frame([Reading(T, 1, 23.25), Reading(RELAY, 2, 1.0)]), -91.0, 6.5, 5_000_000)
    t = f"ms/{site}/{child}"
    assert wait_for(lambda: obs.env(f"{t}/dht22/environment.temperature"))
    assert obs.env(f"{t}/dht22/environment.temperature")["v"] == 23.25
    assert wait_for(lambda: obs.env(f"{t}/relay_1/device.relay"))
    assert obs.env(f"{t}/relay_1/device.relay")["v"] == "on"
    assert obs.env(f"{t}/main/device.rssi")["v"] == -91.0
    meta = json.loads(obs.seen[f"{t}/$meta"])
    assert (meta["via"], meta["radio"], meta["address"]) == ("hub-01", "lora", f"0x{node.nid:08x}")
    assert {c["id"] for c in meta["channels"]} == {"main", "dht22", "relay_1"}

    # the same frame again (a replay), and a frame made with another key: both dropped
    obs.seen.pop(f"{t}/dht22/environment.temperature")
    modem.on_frame(node.frame([Reading(T, 1, 99.0)], seq=node.seq), -90.0, 6.0, 6_000_000)
    stranger = Node(node.nid, bytes(16))
    modem.on_frame(stranger.frame([Reading(T, 1, 98.0)], seq=500), -90.0, 6.0, 7_000_000)
    time.sleep(0.5)
    assert f"{t}/dht22/environment.temperature" not in obs.seen
    assert modem.sent == []                   # nothing to say, and nobody listening


def test_a_command_goes_down_in_the_nodes_receive_window_and_is_acked_when_the_node_reports_it(rig):
    b, obs, modem, node, site, child = rig["b"], rig["obs"], rig["modem"], rig["node"], rig["site"], rig["child"]
    t = f"ms/{site}/{child}"
    obs.publish(f"{t}/relay_1/device.relay/cmd", json.dumps({"v": "on", "id": "c-1"}), qos=1)
    assert wait_for(lambda: b.nodes[node.nid].pending)

    modem.on_frame(node.frame([Reading(T, 1, 20.0)], listening=False), -80.0, 9.0, 10_000_000)
    time.sleep(0.3)
    assert modem.sent == []                   # the node wasn't listening: wait
    modem.on_frame(node.frame([Reading(T, 1, 20.0)], listening=True), -80.0, 9.0, 20_000_000)
    assert wait_for(lambda: modem.sent)
    raw, params, at = modem.sent[0]
    assert params.freq_hz == 869_525_000 and at == 21_000_000          # RX window: 1 s after
    down = lora.decode(raw, lambda _: node.keys)
    assert down.type == DOWN and down.readings == [Reading(RELAY, 2, 1.0)]

    # the node switched the relay and says so: the command is acked, attributed to it
    modem.on_frame(node.frame([Reading(RELAY, 2, 1.0)]), -80.0, 9.0, 30_000_000)
    assert wait_for(lambda: obs.env(f"{t}/relay_1/device.relay/ack"))
    assert obs.env(f"{t}/relay_1/device.relay/ack")["ok"] is True
    assert wait_for(lambda: (obs.env(f"{t}/relay_1/device.relay") or {}).get("cid") == "c-1")
    assert not b.nodes[node.nid].pending


def test_an_unanswered_command_is_acked_unreachable_and_the_downlink_band_keeps_its_ten_percent(rig):
    b, obs, modem, node, site, child, clock = (rig[k] for k in ("b", "obs", "modem", "node", "site", "child", "clock"))
    t = f"ms/{site}/{child}"
    obs.publish(f"{t}/relay_1/device.relay/cmd", json.dumps({"v": "off", "id": "c-2"}), qos=1)
    assert wait_for(lambda: b.nodes[node.nid].pending)
    modem.on_frame(node.frame([], listening=True), -80.0, 9.0, 1_000_000)
    assert len(modem.sent) == 1
    modem.on_frame(node.frame([], listening=True), -80.0, 9.0, 2_000_000)
    assert len(modem.sent) == 1               # 10 %: the band is quiet for 9x the airtime
    for _ in range(2):
        clock[0] += 60
        modem.on_frame(node.frame([], listening=True), -80.0, 9.0, 3_000_000)
    assert len(modem.sent) == 3
    assert wait_for(lambda: obs.env(f"{t}/relay_1/device.relay/ack"))
    ack = obs.env(f"{t}/relay_1/device.relay/ack")
    assert (ack["ok"], ack["err"]) == (False, "unreachable")


def test_a_command_the_node_cannot_take_is_refused_at_once(rig):
    b, obs, node, site, child = rig["b"], rig["obs"], rig["node"], rig["site"], rig["child"]
    t = f"ms/{site}/{child}"
    obs.publish(f"{t}/relay_1/device.relay/cmd", json.dumps({"v": "maybe", "id": "c-3"}), qos=1)
    obs.publish(f"{t}/nowhere/device.relay/cmd", json.dumps({"v": "on", "id": "c-4"}), qos=1)
    assert wait_for(lambda: obs.env(f"{t}/relay_1/device.relay/ack") and obs.env(f"{t}/nowhere/device.relay/ack"))
    assert obs.env(f"{t}/relay_1/device.relay/ack")["err"] == "out_of_range"
    assert obs.env(f"{t}/nowhere/device.relay/ack")["err"] == "not_writable"
    assert not b.nodes[node.nid].pending


def test_naming_a_node(rig):
    b, obs, site, child = rig["b"], rig["obs"], rig["site"], rig["child"]
    obs.publish(f"ms/{site}/{child}/main/device.name/cmd", json.dumps("Weather mast"), qos=1)
    assert wait_for(lambda: json.loads(obs.seen.get(f"ms/{site}/{child}/$meta", "{}")).get("name") == "Weather mast")
    listed = {c["child"]: c for c in rig["api"].get(f"/hubs/{site}/hub-01/children", headers=AUTH).json()}
    assert listed[child]["name"] == "Weather mast"
    assert "Weather mast" in (rig["tmp"] / "lora-nodes.yaml").read_text()


def test_counters_survive_a_restart_so_an_old_frame_stays_a_replay(rig):
    from adapters import lora_bridge
    b, obs, modem, node, site, child = rig["b"], rig["obs"], rig["modem"], rig["node"], rig["site"], rig["child"]
    old = node.frame([Reading(T, 1, 30.0)])
    modem.on_frame(old, -80.0, 9.0, 1_000_000)
    b._save_state(force=True)
    b._client.loop_stop()
    b._client.disconnect()
    m2 = FakeModem()
    b2 = lora_bridge.LoraBridge(rig["cfg"], http=_http(rig["api"]), radio=m2)
    assert b2.nodes[node.nid].up_seq == node.seq
    b2._client.loop_stop()


def test_add_node_keeps_keys_private_and_prints_the_sketch_lines(tmp_path):
    from adapters import lora_bridge
    path = tmp_path / "nodes.yaml"
    ids = {lora_bridge.add_node(path, model="m", channels=["main"], name=None)[0] for _ in range(20)}
    assert len({f"{i:08x}"[-6:] for i in ids}) == 20          # device ids never clash
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    nid, key = next(iter(lora_bridge.load_nodes(path).items()))
    block = lora_bridge.firmware_block(0x1A2B3C4D, bytes(range(16)), ["main", "dht22"])
    assert "#define MS_LORA_NODE_ID 0x1a2b3c4dUL" in block
    assert "#define MS_LORA_KEY { 0x00, 0x01," in block and "1 = dht22" in block


def test_a_433_mhz_hub_answers_on_434_665_at_10_mw(client, broker, tmp_path):  # noqa: F811
    from adapters import lora_bridge
    r = client.post("/keys", json={"site": f"forge-{uuid.uuid4().hex[:6]}", "device": "hub-01", "role": "hub"},
                    headers=AUTH)
    cfg = tmp_path / "lora.yaml"
    cfg.write_text(f"hub: {{ api: {API}, key: {r.json()['key']} }}\nradio: {{ port: none, band: 433 }}\n")
    b = lora_bridge.LoraBridge(cfg, http=_http(client), radio=FakeModem())
    assert (b.up.freq_hz, b.down.freq_hz, b.down.power_dbm) == (433_175_000, 434_665_000, 10)
    assert lora.sub_band(b.up.freq_hz)[2] == 0.10
    cfg.write_text(f"hub: {{ api: {API}, key: {r.json()['key']} }}\nradio: {{ port: none, band: 915 }}\n")
    with pytest.raises(SystemExit, match="band"):
        lora_bridge.LoraBridge(cfg, http=_http(client), radio=FakeModem())
