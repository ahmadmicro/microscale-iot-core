"""Integration: a simulated Shelly Gen2 device -> canonical topics, and a relay write that is
acknowledged by the device's own RPC reply.

Both status paths are exercised, because a device out of the box only speaks one of them:
`<prefix>/events/rpc` (NotifyStatus, on by default) and `<prefix>/status/<component>`
(richer, but its status_ntf flag defaults to off).
"""
import json
import threading

import pytest

from conftest import wait_for
from iotcore import schema

from adapters.shelly_bridge import ShellyBridge, dig

SITE = "t-shelly"

CONFIG = f"""
broker: {{ host: localhost, port: 1883 }}
site: {SITE}
rpc_src: ms-shelly-{SITE}
devices:
  main-clamp:
    topic: shellypro3em-test
    model: shelly.pro-3em
    profile: em3
    source: grid
  water-heater:
    topic: shellyplus1pm-test
    model: shelly.plus-1pm
    profile: switch
    source: grid
    relay: true
  incomer:
    topic: shellyem50-test
    model: shelly.pro-em50
    profile: em1
    source: grid
    channels: {{ 0: grid, 1: load }}
"""

EM_STATUS = {
    "id": 0,
    "a_voltage": 231.5, "b_voltage": 229.8, "c_voltage": 233.1,
    "a_current": 12.4, "b_current": 8.1, "c_current": 15.9,
    "a_act_power": 2750.2, "b_act_power": 1800.5, "c_act_power": 3300.1,
    "a_aprt_power": 2900.0, "a_pf": 0.94, "a_freq": 50.02,
    "total_current": 36.4, "total_act_power": 7850.8, "total_aprt_power": 8100.0,
}
EMDATA_STATUS = {
    "id": 0,
    "a_total_act_energy": 512300.0, "b_total_act_energy": 498100.0,
    "c_total_act_energy": 513000.0, "total_act": 1523400.0, "total_act_ret": 0.0,
}
SWITCH_STATUS = {
    "id": 0, "output": True, "apower": 1850.0, "voltage": 232.1, "current": 8.0,
    "freq": 50.0, "aenergy": {"total": 125080.0}, "temperature": {"tC": 45.2},
}


@pytest.fixture
def bridge(broker, tmp_path):
    path = tmp_path / "shelly.yaml"
    path.write_text(CONFIG)
    b = ShellyBridge(path)
    threading.Thread(target=b.run, daemon=True).start()
    yield b
    b._client.disconnect()


def base(device):
    return f"ms/{SITE}/{device}"


# ---- payload translation (no broker) ----

def test_dig_reaches_nested_keys():
    assert dig(SWITCH_STATUS, "aenergy.total") == 125080.0
    assert dig(SWITCH_STATUS, "temperature.tC") == 45.2
    assert dig(SWITCH_STATUS, "aenergy.missing") is None
    assert dig(SWITCH_STATUS, "output.total") is None      # not a dict, must not raise


def test_unknown_profile_fails_at_config_load(tmp_path):
    """A typo in a profile name must fail on startup, not silently publish nothing."""
    path = tmp_path / "bad.yaml"
    path.write_text(f"site: {SITE}\ndevices:\n  x: {{ topic: t, profile: em9 }}\n")
    with pytest.raises(ValueError, match="unknown Shelly profile"):
        ShellyBridge(path)


# ---- end to end ----

def test_three_phase_clamp_publishes_per_phase_and_totals(broker, observer, bridge):
    obs = observer(f"ms/{SITE}/#")
    obs.publish("shellypro3em-test/status/em:0", json.dumps(EM_STATUS), qos=1)

    b = base("main-clamp")
    assert wait_for(lambda: obs.env(f"{b}/main/electrical.active_power"), timeout=10)
    approx = pytest.approx
    # phases on L1/L2/L3 and totals on main — the convention the Orno meter already set,
    # so a dashboard card binds identically whichever meter is installed
    assert obs.env(f"{b}/L1/electrical.voltage")["v"] == approx(231.5, abs=0.01)
    assert obs.env(f"{b}/L3/electrical.voltage")["v"] == approx(233.1, abs=0.01)
    assert obs.env(f"{b}/L2/electrical.current")["v"] == approx(8.1, abs=0.01)
    assert obs.env(f"{b}/L1/electrical.power_factor")["v"] == approx(0.94, abs=0.01)
    assert obs.env(f"{b}/main/electrical.active_power")["v"] == approx(7850.8, abs=0.1)
    assert obs.env(f"{b}/main/electrical.apparent_power")["v"] == approx(8100.0, abs=0.1)
    # src is stamped for carbon attribution
    assert obs.env(f"{b}/main/electrical.active_power")["src"] == "grid"


def test_energy_counters_pass_through_in_watt_hours(broker, observer, bridge):
    """Gen2 reports Wh, which IS the canonical unit. A helpful conversion here would put
    history out by three orders of magnitude."""
    obs = observer(f"ms/{SITE}/#")
    obs.publish("shellypro3em-test/status/emdata:0", json.dumps(EMDATA_STATUS), qos=1)

    b = base("main-clamp")
    assert wait_for(lambda: obs.env(f"{b}/main/electrical.energy"), timeout=10)
    assert obs.env(f"{b}/main/electrical.energy")["v"] == pytest.approx(1523400.0)
    assert obs.env(f"{b}/L1/electrical.energy")["v"] == pytest.approx(512300.0)
    assert obs.env(f"{b}/main/electrical.energy_export")["v"] == 0.0


def test_notify_status_over_events_rpc_works_out_of_the_box(broker, observer, bridge):
    """status_ntf defaults to OFF on a Gen2 device, so a unit straight out of the box only
    speaks this path. If the bridge needed the other one, it would look broken on arrival."""
    obs = observer(f"ms/{SITE}/#")
    obs.publish("shellyplus1pm-test/events/rpc", json.dumps({
        "src": "shellyplus1pm-test", "dst": "x", "method": "NotifyStatus",
        "params": {"ts": 1757000000.0, "switch:0": SWITCH_STATUS},
    }), qos=1)

    b = base("water-heater")
    assert wait_for(lambda: obs.env(f"{b}/main/electrical.active_power"), timeout=10)
    assert obs.env(f"{b}/main/electrical.active_power")["v"] == pytest.approx(1850.0)
    assert obs.env(f"{b}/main/electrical.energy")["v"] == pytest.approx(125080.0)
    assert obs.env(f"{b}/main/environment.temperature")["v"] == pytest.approx(45.2)
    # a boolean output becomes the canonical enum, not True
    assert obs.env(f"{b}/main/device.relay")["v"] == "on"


def test_two_channel_meter_keeps_its_circuits_apart(broker, observer, bridge):
    """A two-channel EM measures two DIFFERENT circuits. Publishing both on `main` would
    silently add them together in every rollup downstream."""
    obs = observer(f"ms/{SITE}/#")
    obs.publish("shellyem50-test/status/em1:0",
                json.dumps({"id": 0, "voltage": 231.0, "act_power": 4200.0}), qos=1)
    obs.publish("shellyem50-test/status/em1:1",
                json.dumps({"id": 1, "voltage": 231.0, "act_power": 1150.0}), qos=1)

    b = base("incomer")
    assert wait_for(lambda: obs.env(f"{b}/load/electrical.active_power"), timeout=10)
    assert obs.env(f"{b}/grid/electrical.active_power")["v"] == pytest.approx(4200.0)
    assert obs.env(f"{b}/load/electrical.active_power")["v"] == pytest.approx(1150.0)


def test_descriptor_learns_the_points_the_device_actually_reports(broker, observer, bridge):
    obs = observer(f"ms/{SITE}/#")
    obs.publish("shellypro3em-test/status/em:0", json.dumps(EM_STATUS), qos=1)

    def channels_so_far():
        meta = obs.seen.get(f"{base('main-clamp')}/$meta")
        return {c["id"] for c in json.loads(meta)["channels"]} if meta else set()

    # $meta is republished as points are learned, so wait for the condition being asserted
    # rather than for any $meta — otherwise this reads a mid-flight snapshot
    assert wait_for(lambda: {"main", "L1", "L2", "L3"} <= channels_so_far(), timeout=10)
    desc = json.loads(obs.seen[f"{base('main-clamp')}/$meta"])
    assert desc["role"] == "meter"
    assert desc["schema_version"] == schema.SCHEMA_VERSION
    channels = {c["id"] for c in desc["channels"]}
    assert {"main", "L1", "L2", "L3"} <= channels


def test_online_topic_tracks_the_device_last_will(broker, observer, bridge):
    obs = observer(f"ms/{SITE}/#")
    obs.publish("shellyplus1pm-test/online", "false", qos=1)
    assert wait_for(lambda: obs.seen.get(f"{base('water-heater')}/$online") == "false",
                    timeout=10)


def test_relay_write_goes_out_as_rpc_and_is_not_echoed(broker, observer, bridge):
    """No optimistic echo: the confirmed state arrives in the device's next status
    notification, so a relay that failed to switch is never reported as switched."""
    obs = observer(f"ms/{SITE}/#", "shellyplus1pm-test/#")
    obs.publish(f"{base('water-heater')}/main/device.relay/cmd",
                json.dumps(schema.build_command("device.relay", "off", cmd_id="s-1")), qos=1)

    assert wait_for(lambda: obs.seen.get("shellyplus1pm-test/rpc"), timeout=10)
    rpc = json.loads(obs.seen["shellyplus1pm-test/rpc"])
    assert rpc["method"] == "Switch.Set"
    assert rpc["params"] == {"id": 0, "on": False}
    assert rpc["src"] == f"ms-shelly-{SITE}"
    assert obs.env(f"{base('water-heater')}/main/device.relay") is None   # nothing echoed


def test_rpc_reply_becomes_a_canonical_ack(broker, observer, bridge):
    """Shelly answers an RPC on <src>/rpc. That reply is a real device-level acknowledgement,
    which is exactly what the canonical /ack topic is for."""
    obs = observer(f"ms/{SITE}/#", "shellyplus1pm-test/#")
    obs.publish(f"{base('water-heater')}/main/device.relay/cmd",
                json.dumps(schema.build_command("device.relay", "on", cmd_id="s-2")), qos=1)
    assert wait_for(lambda: obs.seen.get("shellyplus1pm-test/rpc"), timeout=10)
    rpc_id = json.loads(obs.seen["shellyplus1pm-test/rpc"])["id"]

    obs.publish(f"ms-shelly-{SITE}/rpc",
                json.dumps({"id": rpc_id, "src": "shellyplus1pm-test",
                            "result": {"was_on": False}}), qos=1)

    ack_topic = f"{base('water-heater')}/main/device.relay/ack"
    assert wait_for(lambda: obs.env(ack_topic), timeout=10)
    assert obs.env(ack_topic) == {"id": "s-2", "ok": True, "t": obs.env(ack_topic)["t"]}


def test_an_rpc_error_reply_acks_the_failure(broker, observer, bridge):
    obs = observer(f"ms/{SITE}/#", "shellyplus1pm-test/#")
    obs.publish(f"{base('water-heater')}/main/device.relay/cmd",
                json.dumps(schema.build_command("device.relay", "on", cmd_id="s-3")), qos=1)
    assert wait_for(lambda: obs.seen.get("shellyplus1pm-test/rpc"), timeout=10)
    rpc_id = json.loads(obs.seen["shellyplus1pm-test/rpc"])["id"]

    obs.publish(f"ms-shelly-{SITE}/rpc",
                json.dumps({"id": rpc_id, "error": {"code": -103, "message": "No handler"}}),
                qos=1)

    ack_topic = f"{base('water-heater')}/main/device.relay/ack"
    assert wait_for(lambda: obs.env(ack_topic), timeout=10)
    assert obs.env(ack_topic)["ok"] is False
    assert obs.env(ack_topic)["err"] == "device_error"
