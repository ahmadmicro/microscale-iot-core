"""Profile validation — the load-time gate that makes "the next inverter is a file" safe.

No hardware, no broker: these run everywhere. The point of every test here is that a profile
which would publish something the canonical contract cannot carry fails when it LOADS, not
when it is three hours into a night plan.
"""
import pytest

from conftest import ROOT  # noqa: F401  (puts sdk/ on the path)
from iotcore import schema
from iotcore.inverter import PROFILE_DIR, InverterProfile, ProfileError

SHIPPED = sorted(PROFILE_DIR.glob("*.yaml"))


def parse(**doc):
    base = {"model": "t.test", "transport": "modbus-rtu"}
    return InverterProfile.parse({**base, **doc})


# ---- the profiles we ship ----

@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.stem)
def test_shipped_profile_loads(path):
    profile = InverterProfile.load(path)
    assert profile.model and profile.reads


@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.stem)
def test_shipped_profile_publishes_only_canonical_metrics(path):
    profile = InverterProfile.load(path)
    for spec in (*profile.reads, *profile.writes):
        assert schema.is_metric(spec.metric), spec.metric


@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.stem)
def test_unverified_profiles_say_so(path):
    """A profile that has not met its hardware must never claim it has. The bridge prints a
    warning off this flag, so silence here would be a silent lie about data quality."""
    profile = InverterProfile.load(path)
    assert profile.status in ("verified", "unverified", "reference")


def test_litharv_is_marked_unverified():
    profile = InverterProfile.load("litharv-4k2")
    assert not profile.verified, "the Litharv map is a hypothesis until it is benched"
    assert not profile.writes, "no writes until the read map is confirmed on the unit"


def test_reference_profile_covers_the_whole_v1_1_inverter_surface():
    """The reference profile is what a new vendor profile is copied from, so it should
    exercise every shape: scaled ints, signed ints, 32-bit counters, bools, enum maps,
    multi-channel points and setpoint writes."""
    profile = InverterProfile.load("modbus-reference")
    metrics = {s.metric for s in profile.reads}
    assert {"pv.power", "battery.soc", "battery.power", "grid.available",
            "inverter.state", "electrical.active_power"} <= metrics
    assert {s.channel for s in profile.reads} >= {"main", "mppt-1", "mppt-2", "grid", "load"}
    types = {s.extra.get("type") for s in profile.reads}
    assert {"uint16", "int16", "uint32"} <= types


# ---- what a bad profile must not be allowed to do ----

def test_unknown_metric_is_rejected():
    with pytest.raises(ProfileError, match="not a canonical metric"):
        parse(read=[{"metric": "battery.percentage", "register": 1}])


def test_writing_a_read_only_metric_is_rejected():
    with pytest.raises(ProfileError, match="not writable"):
        parse(write=[{"metric": "battery.soc", "register": 20}])


def test_enum_map_outside_the_registry_is_rejected():
    with pytest.raises(ProfileError, match="not in the registry enum"):
        parse(maps={"m": {"turbo": 9}},
              read=[{"metric": "inverter.state", "register": 40, "map": "m"}])


def test_undeclared_map_reference_is_rejected():
    with pytest.raises(ProfileError, match="not declared"):
        parse(read=[{"metric": "inverter.state", "register": 40, "map": "nope"}])


def test_duplicate_point_is_rejected():
    with pytest.raises(ProfileError, match="duplicate point"):
        parse(read=[{"metric": "battery.soc", "register": 20},
                    {"metric": "battery.soc", "register": 21}])


def test_same_metric_on_two_channels_is_fine():
    profile = parse(read=[{"metric": "pv.power", "channel": "mppt-1", "register": 12},
                          {"metric": "pv.power", "channel": "mppt-2", "register": 15}])
    assert len(profile.reads) == 2


def test_invalid_source_tag_is_rejected():
    with pytest.raises(ProfileError, match="invalid source"):
        parse(read=[{"metric": "pv.power", "register": 12, "source": "sunshine"}])


def test_unknown_transport_is_rejected():
    with pytest.raises(ProfileError, match="unknown transport"):
        InverterProfile.parse({"model": "t", "transport": "carrier-pigeon"})


def test_modbus_point_without_a_register_is_rejected():
    with pytest.raises(ProfileError, match="need a `register`"):
        parse(read=[{"metric": "battery.soc"}])


def test_voltronic_point_without_command_and_index_is_rejected():
    with pytest.raises(ProfileError, match="need `command` and `index`"):
        InverterProfile.parse({"model": "t", "transport": "voltronic-pip",
                               "read": [{"metric": "battery.soc", "command": "QPIGS"}]})


def test_missing_profile_names_where_it_looked():
    with pytest.raises(ProfileError, match="no inverter profile"):
        InverterProfile.load("no-such-inverter")


# ---- maps are declared once and used in both directions ----

def test_one_map_serves_both_read_and_write():
    profile = parse(
        maps={"prio": {"solar": 0, "grid": 3}},
        read=[{"metric": "inverter.output_priority", "register": 51, "map": "prio"}],
        write=[{"metric": "inverter.output_priority", "register": 51, "map": "prio"}])
    assert profile.reads[0].map == {0: "solar", 3: "grid"}     # raw -> canonical
    assert profile.writes[0].map == {"solar": 0, "grid": 3}    # canonical -> raw
