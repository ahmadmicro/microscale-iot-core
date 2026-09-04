"""Profile validation — the load-time gate that makes "the next inverter is a file" safe.

No hardware, no broker: these run everywhere. The point of every test here is that a profile
which would publish something the canonical contract cannot carry fails when it LOADS, not
when it is three hours into a night plan.
"""
import pytest

from conftest import ROOT  # noqa: F401  (puts sdk/ on the path)
from iotcore import schema
from iotcore.profile import PROFILE_DIR, DeviceProfile, ProfileError

SHIPPED = sorted(PROFILE_DIR.glob("*.yaml"))


def parse(**doc):
    base = {"model": "t.test", "transport": "modbus-rtu",
            "provenance": "a test fixture, deliberately not a real register map"}
    return DeviceProfile.parse({**base, **doc})


# ---- the profiles we ship ----

@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.stem)
def test_shipped_profile_loads(path):
    profile = DeviceProfile.load(path)
    assert profile.model and profile.reads


@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.stem)
def test_shipped_profile_publishes_only_canonical_metrics(path):
    profile = DeviceProfile.load(path)
    for spec in (*profile.reads, *profile.writes):
        assert schema.is_metric(spec.metric), spec.metric


@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.stem)
def test_unverified_profiles_say_so(path):
    """A profile that has not met its hardware must never claim it has. The bridge prints a
    warning off this flag, so silence here would be a silent lie about data quality."""
    profile = DeviceProfile.load(path)
    assert profile.status in ("verified", "unverified", "reference")


@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.stem)
def test_shipped_profile_records_where_its_map_came_from(path):
    """Provenance is part of the map. Without it a profile cannot be re-checked when a vendor
    changes firmware, and cannot be trusted by anyone who did not write it."""
    profile = DeviceProfile.load(path)
    if profile.status == "reference":
        return
    assert len(profile.provenance) > 40, f"{path.stem}: provenance is too thin to be useful"


@pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.stem)
def test_shipped_profile_declares_a_device_class(path):
    profile = DeviceProfile.load(path)
    assert profile.role in ("source", "storage", "meter")


def test_battery_profiles_declare_storage_not_source():
    """A battery bank publishing itself as a `source` would land in the wrong half of every
    energy rollup the historian computes."""
    battery = DeviceProfile.load("pylontech-console")
    assert battery.device_class == "battery"
    assert battery.role == "storage"
    assert DeviceProfile.load("deye-sg04lp1").role == "source"


def test_no_shipped_profile_claims_to_be_verified():
    """Nothing here has met its hardware yet. When one does, this test is what has to be
    consciously changed — which is the point."""
    unverified = [p.stem for p in SHIPPED if DeviceProfile.load(p).status == "unverified"]
    assert set(unverified) == {"deye-sg04lp1", "litharv-4k2", "must-pv18",
                               "pylontech-console", "srne-mppt", "voltronic-axpert"}


def test_writes_are_disabled_on_the_riskiest_profiles():
    """Where the map is a guess, or a register is known to pack several settings, writes stay
    off until the read map has been confirmed on the unit."""
    for name in ("litharv-4k2", "deye-sg04lp1", "must-pv18"):
        assert not DeviceProfile.load(name).writes, f"{name} must not write yet"


def test_deye_does_not_write_the_packed_flag_register():
    """Register 232 holds grid-charge as one bit among other flags. Writing the whole word
    would clobber settings the profile knows nothing about, and the facade has no
    read-modify-write."""
    deye = DeviceProfile.load("deye-sg04lp1")
    packed = [r for r in deye.reads if r.extra.get("bitmask")]
    assert packed, "the grid-charge bit should still be READABLE"
    assert not any(w.extra.get("register") == 232 for w in deye.writes)


def test_litharv_is_marked_unverified():
    profile = DeviceProfile.load("litharv-4k2")
    assert not profile.verified, "the Litharv map is a hypothesis until it is benched"
    assert not profile.writes, "no writes until the read map is confirmed on the unit"


def test_reference_profile_covers_the_whole_v1_1_inverter_surface():
    """The reference profile is what a new vendor profile is copied from, so it should
    exercise every shape: scaled ints, signed ints, 32-bit counters, bools, enum maps,
    multi-channel points and setpoint writes."""
    profile = DeviceProfile.load("modbus-reference")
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
        DeviceProfile.parse({"model": "t", "transport": "carrier-pigeon",
                             "provenance": "x" * 50})


def test_modbus_point_without_a_register_is_rejected():
    with pytest.raises(ProfileError, match="need a `register`"):
        parse(read=[{"metric": "battery.soc"}])


def test_voltronic_point_without_command_and_index_is_rejected():
    with pytest.raises(ProfileError, match="need `command` and `index`"):
        DeviceProfile.parse({"model": "t", "transport": "voltronic-pip",
                             "provenance": "x" * 50,
                             "read": [{"metric": "battery.soc", "command": "QPIGS"}]})


def test_missing_profile_names_where_it_looked():
    with pytest.raises(ProfileError, match="no device profile"):
        DeviceProfile.load("no-such-inverter")


def test_provenance_is_required():
    with pytest.raises(ProfileError, match="missing `provenance`"):
        DeviceProfile.parse({"model": "t", "transport": "modbus-rtu"})


def test_reference_profiles_are_exempt_from_provenance():
    profile = DeviceProfile.parse(
        {"model": "t", "transport": "modbus-rtu", "status": "reference"})
    assert profile.status == "reference"


def test_unknown_device_class_is_rejected():
    with pytest.raises(ProfileError, match="unknown device_class"):
        DeviceProfile.parse({"model": "t", "transport": "modbus-rtu",
                             "device_class": "toaster", "provenance": "x" * 50})


def test_unknown_status_is_rejected():
    """'status: probably fine' must not be expressible."""
    with pytest.raises(ProfileError, match="unknown status"):
        DeviceProfile.parse({"model": "t", "transport": "modbus-rtu",
                             "status": "mostly", "provenance": "x" * 50})


def test_bad_byte_selector_is_rejected():
    with pytest.raises(ProfileError, match="byte must be"):
        parse(read=[{"metric": "battery.soc", "register": 1, "byte": "middle"}])


def test_console_profiles_cannot_declare_writes():
    """The Pylontech console is a reporting interface. A profile that thinks it can set
    something there would fail silently at runtime; fail it at load instead."""
    with pytest.raises(ProfileError, match="read-only"):
        DeviceProfile.parse({
            "model": "t", "transport": "pylontech-console", "device_class": "battery",
            "provenance": "x" * 50,
            "read": [{"metric": "battery.soc", "index": 12}],
            "write": [{"metric": "battery.soc_floor", "index": 3}]})


# ---- maps are declared once and used in both directions ----

def test_one_map_serves_both_read_and_write():
    profile = parse(
        maps={"prio": {"solar": 0, "grid": 3}},
        read=[{"metric": "inverter.output_priority", "register": 51, "map": "prio"}],
        write=[{"metric": "inverter.output_priority", "register": 51, "map": "prio"}])
    assert profile.reads[0].map == {0: "solar", 3: "grid"}     # raw -> canonical
    assert profile.writes[0].map == {"solar": 0, "grid": 3}    # canonical -> raw
