"""The canonical contract tests: registry sanity + envelopes/descriptors/commands validate
against the JSON Schemas. These are the CI gate for the schema freeze.

The load-bearing test here is `test_v1_0_registry_is_frozen`: it pins every v1.0 metric's unit
and kind, so a future edit that would silently break a v1.0 consumer fails in CI instead of in
the field. Everything v1.1 adds is checked to be exactly that — an addition.
"""
import json

import jsonschema
import pytest

from conftest import ROOT
from iotcore import schema

CANONICAL = ROOT / "schema" / "canonical"
ENVELOPE_SCHEMA = json.loads((CANONICAL / "reading.envelope.schema.json").read_text())
DESCRIPTOR_SCHEMA = json.loads((CANONICAL / "device-descriptor.schema.json").read_text())
COMMAND_SCHEMA = json.loads((CANONICAL / "command.envelope.schema.json").read_text())
ACK_SCHEMA = COMMAND_SCHEMA["$defs"]["ack"]
SITE_SCHEMA = json.loads((CANONICAL / "site.schema.json").read_text())

# The frozen v1.0 surface, captured at tag schema-v1.0. Never edit an entry — that is the
# MAJOR-bump decision this table exists to make loud. Adding v1.1 metrics does not touch it.
V1_0_METRICS = {
    "electrical.voltage": ("V", "gauge"),
    "electrical.current": ("A", "gauge"),
    "electrical.active_power": ("W", "gauge"),
    "electrical.reactive_power": ("var", "gauge"),
    "electrical.apparent_power": ("V.A", "gauge"),
    "electrical.power_factor": ("1", "gauge"),
    "electrical.frequency": ("Hz", "gauge"),
    "electrical.energy": ("W.h", "counter"),
    "electrical.energy_export": ("W.h", "counter"),
    "environment.temperature": ("Cel", "gauge"),
    "environment.humidity": ("%", "gauge"),
    "environment.co2": ("[ppm]", "gauge"),
    "environment.occupancy": ("1", "gauge"),
    "environment.pressure": ("hPa", "gauge"),
    "environment.illuminance": ("lx", "gauge"),
    "environment.contact": ("enum", "state"),
    "environment.leak": ("bool", "state"),
    "fuel.level": ("L", "gauge"),
    "fuel.level_fraction": ("1", "gauge"),
    "fuel.flow": ("L/h", "gauge"),
    "fuel.consumed": ("L", "counter"),
    "genset.run_hours": ("h", "counter"),
    "genset.state": ("enum", "state"),
    "flow.volumetric": ("m3/h", "gauge"),
    "flow.volume_total": ("m3", "counter"),
    "flow.mass": ("kg/h", "gauge"),
    "light.brightness": ("%", "gauge"),
    "light.color_temp": ("K", "gauge"),
    "light.color": ("rgb-hex", "state"),
    "production.count": ("1", "counter"),
    "production.rate": ("/h", "gauge"),
    "device.relay": ("enum", "state"),
    "device.online": ("bool", "state"),
    "device.rssi": ("dB[mW]", "gauge"),
    "device.battery": ("%", "gauge"),
}

V1_0_WRITABLE = {"device.relay", "light.brightness", "light.color_temp", "light.color"}


# ---- registry sanity ----

def test_registry_loads_and_is_wellformed():
    assert schema.SCHEMA_VERSION == "1.5"
    for metric in schema._METRICS:
        assert schema.canonical_unit(metric), metric
        assert schema.kind(metric) in ("gauge", "counter", "state"), metric
        category, _, name = metric.partition(".")
        assert category and name, f"metric key must be category.name: {metric}"


def test_v1_0_registry_is_frozen():
    """Every v1.0 metric still exists with the same unit and kind. Breaking one is MAJOR."""
    for metric, (unit, kind) in V1_0_METRICS.items():
        assert schema.is_metric(metric), f"v1.0 metric {metric} was removed"
        assert schema.canonical_unit(metric) == unit, f"{metric} unit changed — MAJOR"
        assert schema.kind(metric) == kind, f"{metric} kind changed — MAJOR"


def test_v1_1_is_purely_additive():
    added = set(schema._METRICS) - set(V1_0_METRICS)
    assert added, "v1.1 should add metrics"
    assert {schema.category(m) for m in added} <= {
        "battery", "pv", "inverter", "grid", "genset",
        "security",                                    # v1.2
        "hub", "device",                               # v1.3
        "level", "soil", "position",                   # v1.5: LoRaWAN field sensors
    }
    assert {m for m in added if schema.category(m) == "device"} == {
        "device.name",                                 # v1.3: "Name it"
        "device.snr",                                  # v1.5: LoRa signal
    }


def test_security_metrics_leave_people_counting_to_occupancy():
    """v1.2: a camera's person count is environment.occupancy, not a second security metric —
    a room with a PIR sensor and a camera must roll up into one number."""
    assert not schema.is_metric("security.person")
    assert schema.canonical_unit("security.motion") == "bool"
    assert schema.kind("security.vehicles") == "gauge"
    assert not schema.is_writable("security.recording")
    # sound is a category, not a raw model label: the contract must not move when the
    # model's labelmap does
    assert schema.enum_values("security.sound")[0] == "none"
    assert "fire_alarm" not in schema.enum_values("security.sound")
    assert schema.canonical_unit("security.transcript") == "text"


def test_every_enum_metric_declares_its_values():
    for metric in schema._METRICS:
        if schema.canonical_unit(metric) == "enum":
            assert schema.enum_values(metric), f"{metric} is an enum with no values declared"


def test_enum_values_survive_yaml_parsing():
    """YAML 1.1 turns bare off/on/no/yes/none into booleans and nulls, so an unquoted
    `enum: [off, on]` silently becomes [False, True] and every string comparison against
    it fails. Quote them in the registry; this test is what keeps them quoted."""
    for metric in schema._METRICS:
        for value in schema.enum_values(metric) or []:
            assert isinstance(value, str), (
                f"{metric} enum value {value!r} was coerced by YAML — quote it in metrics.yaml")


def test_relay_enum_is_the_strings_the_whole_stack_publishes():
    assert schema.enum_values("device.relay") == ["off", "on"]


def test_writable_metrics_are_the_control_plane():
    writable = {m for m in schema._METRICS if schema.is_writable(m)}
    assert V1_0_WRITABLE <= writable, "a v1.0 writable point stopped being writable"
    assert writable - V1_0_WRITABLE == {
        "battery.soc_floor", "battery.charge_current_limit",
        "inverter.grid_charge", "inverter.output_priority", "inverter.charge_priority",
        "grid.import_limit", "genset.command",
        "hub.permit_join",                              # v1.3: "Add a device"
        "hub.pair_code",                                # v1.4: pair a Matter device by its code
        "device.name",                                  # v1.3: "Name it"
    }


def test_storage_metrics_are_distinct_from_a_sensors_own_cell():
    """device.battery is a coin cell in %; battery.soc is a bank. Conflating them is the bug."""
    assert schema.category("device.battery") == "device"
    assert schema.category("battery.soc") == "battery"
    assert schema.canonical_unit("battery.capacity_usable") == "W.h"


# ---- envelope validation against the frozen JSON Schema ----

def _valid(env):
    jsonschema.validate(env, ENVELOPE_SCHEMA)


def test_minimal_envelope_validates():
    _valid(schema.build_envelope("electrical.active_power", 1500))


def test_full_envelope_validates():
    _valid(schema.build_envelope("electrical.energy", 125000.0, quality="stale",
                                 source="generator", seq=42))


def test_medium_envelope_validates():
    env = schema.build_envelope("flow.volumetric", 3.2, medium="water", seq=1)
    _valid(env)
    assert env["medium"] == "water"


def test_state_and_bool_values_validate():
    _valid(schema.build_envelope("device.relay", "on"))
    _valid(schema.build_envelope("environment.leak", True))
    _valid(schema.build_envelope("light.color", "#ff8800"))


def test_quality_good_is_omitted():
    assert "q" not in schema.build_envelope("electrical.voltage", 230.0)


def test_envelope_schema_rejects_unknown_fields():
    env = schema.build_envelope("electrical.voltage", 230.0)
    env["extra"] = 1
    with pytest.raises(jsonschema.ValidationError):
        _valid(env)


@pytest.mark.parametrize("kwargs", [
    {"quality": "excellent"},
    {"source": "nuclear"},
    {"medium": "beer"},
])
def test_build_envelope_rejects_bad_dimensions(kwargs):
    with pytest.raises(schema.SchemaError):
        schema.build_envelope("electrical.voltage", 230.0, **kwargs)


def test_build_envelope_rejects_unknown_metric():
    with pytest.raises(schema.SchemaError):
        schema.build_envelope("electrical.wattage", 1)


def test_v1_1_metrics_produce_valid_envelopes():
    _valid(schema.build_envelope("battery.soc", 78.0, source="battery"))
    _valid(schema.build_envelope("battery.power", -1450.0, source="battery"))
    _valid(schema.build_envelope("pv.power", 3120.0, source="solar", seq=7))
    _valid(schema.build_envelope("inverter.state", "inverting"))
    _valid(schema.build_envelope("grid.available", False))
    _valid(schema.build_envelope("genset.load_fraction", 0.42, source="generator"))


def test_cid_attributes_a_reading_to_its_command():
    env = schema.build_envelope("device.relay", "off", cid="01J9K2")
    _valid(env)
    assert env["cid"] == "01J9K2"
    assert "cid" not in schema.build_envelope("device.relay", "off")


# ---- command plane (v1.1) ----

def _valid_cmd(cmd):
    jsonschema.validate(cmd, COMMAND_SCHEMA)


def test_bare_scalar_command_is_still_valid():
    """The v1.0 form the dashboard sends today must keep validating — this is the whole
    back-compatibility promise of the command plane."""
    for payload in ("off", 40, True):
        _valid_cmd(payload)
        value, meta = schema.parse_command(payload)
        assert value == payload and meta == {}


def test_command_envelope_validates_and_round_trips():
    cmd = schema.build_command(
        "device.relay", "off", cmd_id="01J9K2", by="hems-kernel",
        priority=40, ttl=900, reason="protect 8 h reserve")
    _valid_cmd(cmd)
    value, meta = schema.parse_command(cmd)
    assert value == "off"
    assert meta == {"id": "01J9K2", "by": "hems-kernel", "prio": 40,
                    "ttl": 900, "reason": "protect 8 h reserve"}


def test_command_envelope_rejects_unknown_fields():
    cmd = schema.build_command("device.relay", "on")
    cmd["urgency"] = "high"
    with pytest.raises(jsonschema.ValidationError):
        _valid_cmd(cmd)


def test_parse_command_rejects_an_envelope_with_no_value():
    with pytest.raises(schema.SchemaError):
        schema.parse_command({"id": "01J9K2", "by": "hems-agent"})


@pytest.mark.parametrize("metric, value", [
    ("electrical.voltage", 230.0),          # not writable
    ("device.relay", "maybe"),              # not in the metric's enum
    ("inverter.output_priority", "diesel"),  # not in the metric's enum
    ("battery.soc_floor", 140),             # outside the registry range
    ("inverter.grid_charge", "yes"),        # boolean point given a string
])
def test_build_command_refuses_values_a_point_cannot_hold(metric, value):
    with pytest.raises(schema.SchemaError):
        schema.build_command(metric, value)


def test_build_command_accepts_the_v1_1_setpoints():
    _valid_cmd(schema.build_command("battery.soc_floor", 25))
    _valid_cmd(schema.build_command("inverter.grid_charge", True, ttl=5400))
    _valid_cmd(schema.build_command("genset.command", "start", by="hems-agent", ttl=60,
                                    reason="approved by user; outside quiet hours"))


def test_ack_confirms_or_refuses():
    ok = schema.build_ack("01J9K2", True, state="off")
    jsonschema.validate(ok, ACK_SCHEMA)
    assert ok["state"] == "off"

    refused = schema.build_ack("01J9K2", False, err="min_off_time", retry_after=187)
    jsonschema.validate(refused, ACK_SCHEMA)
    assert refused["retry_after"] == 187


def test_ack_must_say_why_it_refused():
    with pytest.raises(schema.SchemaError):
        schema.build_ack("01J9K2", False)
    with pytest.raises(schema.SchemaError):
        schema.build_ack("01J9K2", False, err="because")


# ---- site model (v1.1) ----

def test_site_example_validates():
    site = json.loads((CANONICAL / "examples" / "site.example.json").read_text())
    jsonschema.validate(site, SITE_SCHEMA)
    assert site["schema_version"] == schema.SCHEMA_VERSION


def test_minimal_site_validates():
    jsonschema.validate({"schema_version": "1.1", "site": "acme-lagos"}, SITE_SCHEMA)


def test_site_schema_rejects_unknown_fields():
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"schema_version": "1.1", "site": "s", "batteries": 2}, SITE_SCHEMA)


def test_site_never_shed_is_authored_not_derived():
    """The one list a controller must never write for itself, so it has to exist here."""
    site = json.loads((CANONICAL / "examples" / "site.example.json").read_text())
    assert site["never_shed"], "the example must model a real never-shed set"


# ---- descriptor validation for every adapter family ----

def _valid_desc(desc):
    jsonschema.validate(desc, DESCRIPTOR_SCHEMA)
    assert None not in desc.values(), "unset optionals must be omitted, not null"


def test_sdk_adapter_descriptor_validates():
    from adapters.simulator import DieselTank, MainMeter
    _valid_desc(MainMeter(site="s", device_id="d").__class__._descriptor(
        MainMeter(site="s", device_id="d")))
    _valid_desc(DieselTank(site="s", device_id="d")._descriptor())


def test_modbus_adapter_descriptor_validates():
    from adapters.orno_we516 import OrnoWE516
    meter = OrnoWE516(site="s", device_id="d", modbus_tcp="localhost:1502")
    desc = meter._descriptor()
    _valid_desc(desc)
    assert {c["id"] for c in desc["channels"]} == {"main", "L1", "L2", "L3"}


def test_bridge_descriptors_validate(tmp_path):
    from adapters.tasmota_bridge import TasmotaBridge
    from adapters.zigbee2mqtt_bridge import Zigbee2MqttBridge
    tas = tmp_path / "t.yaml"
    tas.write_text("site: s\ndevices:\n  p1: { topic: t1, relay: true }\n")
    z2m = tmp_path / "z.yaml"
    z2m.write_text("site: s\ndevices:\n  b1: { name: n1, relay: true, light: true }\n")
    tb = TasmotaBridge(tas)
    zb = Zigbee2MqttBridge(z2m)
    _valid_desc(tb._descriptor(tb.devices[0]))
    _valid_desc(zb._descriptor(zb.devices[0]))


def test_descriptor_carries_the_v1_1_control_fields():
    """A load that can be shed has to say what it is, what it draws, and what a lost
    controller should mean for it."""
    from iotcore.adapter import Adapter, command, point

    class Breaker(Adapter):
        model = "tongou.to-q-sy1-jzt"
        source = "grid"
        role = "load"
        rated_power_w = 1500
        priority = 40
        failsafe = "off"
        fed_by = "db-main"
        bus = "essential"
        points = [point("device.relay"), point("electrical.active_power")]
        commands = [command("device.relay")]
        constraints = {
            "device.relay": {"min_off_s": 300, "min_on_s": 120,
                             "max_cycles_per_hour": 6, "switch_latency_s": 3},
        }

    desc = Breaker(site="habeeb-lagos", device_id="din-03")._descriptor()
    _valid_desc(desc)
    assert desc["role"] == "load" and desc["failsafe"] == "off"
    assert desc["bus"] == "essential" and desc["fed_by"] == "db-main"
    (channel,) = desc["channels"]
    assert channel["constraints"]["device.relay"]["min_off_s"] == 300


def test_constraints_only_ride_channels_that_expose_the_metric():
    from iotcore.adapter import Adapter, point

    class Meter(Adapter):
        points = [point("electrical.voltage", channel="L1"),
                  point("electrical.voltage", channel="L2")]
        constraints = {"device.relay": {"min_off_s": 300}}   # metric this device doesn't expose

    desc = Meter(site="s", device_id="d")._descriptor()
    _valid_desc(desc)
    assert all("constraints" not in c for c in desc["channels"])


def test_v1_0_descriptor_still_validates():
    """A descriptor written before v1.1 — no role, no constraints — must keep validating."""
    _valid_desc({
        "schema_version": "1.0", "device_id": "plug-01", "site": "acme-lagos",
        "adapter": "tasmotabridge@0.1",
        "channels": [{"id": "main", "points": ["device.relay"]}],
    })


# ---- every metric named anywhere must exist in the registry ----

def test_bridge_maps_reference_known_metrics():
    from adapters.tasmota_bridge import ENERGY_MAP
    from adapters.zigbee2mqtt_bridge import ELECTRICAL_MAP, SENSOR_MAP
    for metric, _ in (*ENERGY_MAP.values(), *SENSOR_MAP.values(), *ELECTRICAL_MAP.values()):
        assert schema.is_metric(metric), metric


def test_orno_points_reference_known_metrics():
    from adapters.orno_we516 import OrnoWE516
    for p in OrnoWE516.points:
        assert schema.is_metric(p.metric), p.metric
        assert "register" in p.extra, p.metric
