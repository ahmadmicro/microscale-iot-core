"""Integration: a profiled inverter -> canonical topics, and a commanded setpoint that is
CONFIRMED by reading the device back.

Two transports, two fakes, no hardware:
  - modbus-rtu   against a pymodbus TCP server holding the reference profile's registers
  - voltronic-pip against a PIP-speaking inverter on a pty, so the CRC, framing and field
                  parsing are all exercised for real
"""
import json
import struct
import threading
import time

import pytest

pymodbus = pytest.importorskip("pymodbus")
from pymodbus.datastore import (ModbusSequentialDataBlock, ModbusServerContext,  # noqa: E402
                                ModbusSlaveContext)
from pymodbus.server import StartTcpServer  # noqa: E402

from conftest import wait_for  # noqa: E402
from iotcore import schema  # noqa: E402
from iotcore import CommandRefused  # noqa: E402
from iotcore.profile import DeviceProfile, ProfileAdapter, VoltronicTransport  # noqa: E402

SITE = "t-inv"
BASE = f"ms/{SITE}/inv-t1"

# register -> value, matching adapters/profiles/modbus-reference.yaml
REGISTERS = {
    10: 3120, 11: 82, 12: 2558,          # mppt-1: 312.0 V, 8.2 A, 2558 W
    13: 2980, 14: 71, 15: 2115,          # mppt-2
    20: 78,                              # battery.soc %
    21: 5312,                            # battery.voltage 53.12 V
    22: 0xFFFF & -184,                   # battery.current -18.4 A (discharging), int16
    23: 0xFFFF & -975,                   # battery.power -975 W
    24: 291,                             # battery.temperature 29.1 C
    30: 2301, 31: 4998, 32: 0xFFFF & -420,   # grid 230.1 V, 49.98 Hz, -420 W
    33: 4673,                            # load 4673 W
    34: 1,                               # grid.available -> True
    40: 3,                               # inverter.state -> "inverting"
    41: 415,                             # inverter.temperature 41.5 C
    50: 0,                               # inverter.grid_charge -> False
    51: 1,                               # inverter.output_priority -> "solar_battery"
    52: 40,                              # battery.charge_current_limit 40 A
    53: 20,                              # battery.soc_floor 20 %
}


def _free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("localhost", 0))
        return s.getsockname()[1]


def _start_modbus_inverter() -> int:
    """A fresh simulated inverter on its own port. Fresh matters: the write tests change
    setpoint registers, so a shared server would make the read assertions order-dependent."""
    regs = [0] * 300
    for addr, value in REGISTERS.items():
        regs[addr] = value
    regs[16], regs[17] = struct.unpack(">HH", struct.pack(">I", 1250))   # pv.energy uint32
    # pymodbus 3.8 datastore serves block index addr+1 -> pad one leading word
    store = ModbusSlaveContext(hr=ModbusSequentialDataBlock(0, [0] + regs))
    ctx = ModbusServerContext(slaves=store, single=True)
    port = _free_port()
    threading.Thread(target=lambda: StartTcpServer(context=ctx, address=("localhost", port)),
                     daemon=True).start()
    time.sleep(0.8)
    return port


@pytest.fixture(scope="module", autouse=True)
def clean_site(broker):
    """Clear this site's retained topics before the module runs.

    Adapters publish RETAINED, and their threads outlive a test, so a previous run leaves
    last-known values on the broker. Without this the first assertion can read a stale value
    from an earlier run instead of the one this test's simulator is serving — a failure that
    looks like a decoding bug and isn't."""
    import uuid

    import paho.mqtt.client as mqtt
    c = mqtt.Client(client_id=f"purge-{uuid.uuid4().hex[:6]}")
    seen: list[str] = []
    c.on_message = lambda cl, u, m: seen.append(m.topic)
    c.connect("localhost", 1883)
    c.subscribe(f"ms/{SITE}/#", qos=1)
    c.loop_start()
    time.sleep(0.6)
    for topic in seen:
        c.publish(topic, payload=None, retain=True)
    time.sleep(0.4)
    c.loop_stop()
    c.disconnect()


@pytest.fixture(scope="module")
def modbus_inverter():
    """Shared by the read-only assertions."""
    return _start_modbus_inverter()


@pytest.fixture
def writable_inverter():
    """Per-test, because these mutate registers."""
    return _start_modbus_inverter()


def _adapter(modbus_port, device="inv-t1"):
    profile = DeviceProfile.load("modbus-reference")
    ProfileAdapter.poll_interval = 1.0
    return ProfileAdapter(profile, tcp=f"localhost:{modbus_port}",
                           site=SITE, device_id=device)


def test_modbus_profile_publishes_canonical_topics(broker, observer, modbus_inverter):
    obs = observer(f"ms/{SITE}/#")
    threading.Thread(target=_adapter(modbus_inverter).run, daemon=True).start()

    assert wait_for(lambda: obs.env(f"{BASE}/main/battery.soc"), timeout=10)
    approx = pytest.approx

    # per-string PV on channels, not per-string metrics
    assert obs.env(f"{BASE}/mppt-1/pv.voltage")["v"] == approx(312.0, abs=0.05)
    assert obs.env(f"{BASE}/mppt-2/pv.power")["v"] == 2115
    assert obs.env(f"{BASE}/main/pv.energy")["v"] == 125000        # 0.1 kWh -> W.h

    # battery: signed current and power survive the int16 round trip
    assert obs.env(f"{BASE}/main/battery.soc")["v"] == 78
    assert obs.env(f"{BASE}/main/battery.voltage")["v"] == approx(53.12, abs=0.01)
    assert obs.env(f"{BASE}/main/battery.current")["v"] == approx(-18.4, abs=0.05)
    assert obs.env(f"{BASE}/main/battery.power")["v"] == -975

    # grid vs load on separate channels; a bool metric arrives as a bool, not 1
    assert obs.env(f"{BASE}/grid/electrical.active_power")["v"] == -420
    assert obs.env(f"{BASE}/load/electrical.active_power")["v"] == 4673
    assert obs.env(f"{BASE}/main/grid.available")["v"] is True

    # enum maps decode to the canonical value, not the raw register
    assert obs.env(f"{BASE}/main/inverter.state")["v"] == "inverting"
    assert obs.env(f"{BASE}/main/inverter.output_priority")["v"] == "solar_battery"


def test_envelopes_carry_source_tags_for_carbon_attribution(broker, observer, modbus_inverter):
    obs = observer(f"ms/{SITE}/#")
    threading.Thread(target=_adapter(modbus_inverter, "inv-t2").run, daemon=True).start()
    base = f"ms/{SITE}/inv-t2"

    assert wait_for(lambda: obs.env(f"{base}/mppt-1/pv.power"), timeout=10)
    assert obs.env(f"{base}/mppt-1/pv.power")["src"] == "solar"
    assert obs.env(f"{base}/main/battery.soc")["src"] == "battery"
    assert obs.env(f"{base}/grid/electrical.voltage")["src"] == "grid"


def test_descriptor_declares_the_writable_setpoints(broker, observer, modbus_inverter):
    obs = observer(f"ms/{SITE}/#")
    threading.Thread(target=_adapter(modbus_inverter, "inv-t3").run, daemon=True).start()

    assert wait_for(lambda: obs.seen.get(f"ms/{SITE}/inv-t3/$meta"), timeout=10)
    desc = json.loads(obs.seen[f"ms/{SITE}/inv-t3/$meta"])
    assert desc["role"] == "source"
    assert desc["schema_version"] == schema.SCHEMA_VERSION
    points = {p for c in desc["channels"] for p in c["points"]}
    assert {"inverter.grid_charge", "battery.soc_floor", "inverter.output_priority"} <= points


def test_setpoint_write_is_confirmed_by_reading_it_back(broker, observer, writable_inverter):
    """The whole reason writes go through a read-back: an inverter that ignores or clamps a
    write must not produce a state topic claiming it worked."""
    obs = observer(f"ms/{SITE}/#")
    threading.Thread(target=_adapter(writable_inverter, "inv-t4").run, daemon=True).start()
    base = f"ms/{SITE}/inv-t4"
    assert wait_for(lambda: obs.env(f"{base}/main/battery.soc_floor"), timeout=10)

    cmd = schema.build_command("battery.soc_floor", 35, cmd_id="c-1",
                               by="hems-kernel", reason="protect tonight's reserve")
    obs.publish(f"{base}/main/battery.soc_floor/cmd", json.dumps(cmd), qos=1)

    assert wait_for(lambda: obs.env(f"{base}/main/battery.soc_floor/ack"), timeout=10)
    ack = obs.env(f"{base}/main/battery.soc_floor/ack")
    assert ack == {"id": "c-1", "ok": True, "t": ack["t"], "state": 35}

    # the state topic reports the value read BACK from the device, tagged with the command id
    assert wait_for(lambda: obs.env(f"{base}/main/battery.soc_floor")["v"] == 35, timeout=10)
    assert obs.env(f"{base}/main/battery.soc_floor")["cid"] == "c-1"


def test_enum_setpoint_writes_through_its_map(broker, observer, writable_inverter):
    obs = observer(f"ms/{SITE}/#")
    threading.Thread(target=_adapter(writable_inverter, "inv-t5").run, daemon=True).start()
    base = f"ms/{SITE}/inv-t5"
    assert wait_for(lambda: obs.env(f"{base}/main/inverter.output_priority"), timeout=10)

    obs.publish(f"{base}/main/inverter.output_priority/cmd",
                json.dumps(schema.build_command("inverter.output_priority", "solar_grid",
                                                cmd_id="c-2")), qos=1)

    # the ack is published AFTER the state, so wait on the ack — waiting on the state and
    # then reading the ack is a race that passes most of the time
    assert wait_for(lambda: obs.env(f"{base}/main/inverter.output_priority/ack"), timeout=10)
    assert obs.env(f"{base}/main/inverter.output_priority/ack")["ok"] is True
    assert obs.env(f"{base}/main/inverter.output_priority")["v"] == "solar_grid"


def test_bare_scalar_command_still_works(broker, observer, writable_inverter):
    """The v1.0 form the dashboard sends: no id, so no ack — but the write must still land."""
    obs = observer(f"ms/{SITE}/#")
    threading.Thread(target=_adapter(writable_inverter, "inv-t6").run, daemon=True).start()
    base = f"ms/{SITE}/inv-t6"
    assert wait_for(lambda: obs.env(f"{base}/main/battery.charge_current_limit"), timeout=10)

    obs.publish(f"{base}/main/battery.charge_current_limit/cmd", "55", qos=1)

    assert wait_for(
        lambda: obs.env(f"{base}/main/battery.charge_current_limit")["v"] == 55, timeout=10)
    assert obs.env(f"{base}/main/battery.charge_current_limit/ack") is None


# ---- voltronic PIP transport, against a fake inverter on a pty ----

QPIGS = ("(230.1 49.9 229.8 50.0 1250 1180 24 402 53.10 018 078 041 08.2 312.0 "
         "00.00 00000 00110110 00 00 02558 010")
QPIRI = ("230.0 21.7 230.0 50.0 21.7 5000 4000 48.0 50.0 44.0 57.6 54.0 2 30 060 0 2 1 "
         "9 01 0 0 54.0 0 1")
QMOD = "B"


class FakePipInverter:
    """Answers PIP commands on a pty with a correctly framed, CRC-terminated response."""

    RESPONSES = {"QPIGS": QPIGS.lstrip("("), "QPIRI": QPIRI, "QMOD": QMOD, "QPI": "PI30"}

    def __init__(self):
        import os
        self.master, self.slave = os.openpty()
        self.name = os.ttyname(self.slave)
        self._stop = False
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        import os
        buf = b""
        while not self._stop:
            try:
                buf += os.read(self.master, 256)
            except OSError:
                return
            while b"\r" in buf:
                frame, _, buf = buf.partition(b"\r")
                cmd = frame[:-2].decode("ascii", errors="replace")   # strip the CRC
                body = self.RESPONSES.get(cmd, "NAK")
                payload = b"(" + body.encode("ascii")
                os.write(self.master, payload + VoltronicTransport.crc16(payload[1:]) + b"\r")


@pytest.fixture
def pip_inverter():
    return FakePipInverter()


def test_voltronic_crc_matches_the_published_vectors():
    """The PIP CRC is CRC16/XMODEM with control bytes escaped; these are the vectors every
    community implementation agrees on."""
    assert VoltronicTransport.crc16(b"QPI") == bytes([0xBE, 0xAC])
    assert VoltronicTransport.crc16(b"QPIGS") == bytes([0xB7, 0xA9])


def test_voltronic_profile_decodes_a_real_qpigs_frame(pip_inverter):
    profile = DeviceProfile.load("litharv-4k2")
    transport = VoltronicTransport(profile, serial_port=pip_inverter.name)
    readings = transport.read_all(profile.reads)
    approx = pytest.approx

    assert readings[("battery.soc", "main")] == 78
    assert readings[("battery.voltage", "main")] == approx(53.10, abs=0.01)
    assert readings[("pv.power", "mppt-1")] == 2558
    assert readings[("pv.voltage", "mppt-1")] == approx(312.0, abs=0.01)
    assert readings[("electrical.active_power", "load")] == 1180
    assert readings[("electrical.voltage", "grid")] == approx(230.1, abs=0.01)
    # charge current 018 minus discharge current 00.00 -> signed +18
    assert readings[("battery.current", "main")] == approx(18.0, abs=0.01)
    # QMOD "B" and the QPIRI priority fields come back as canonical enum values
    assert readings[("inverter.state", "main")] == "B"
    assert readings[("inverter.output_priority", "main")] == "2"


def test_voltronic_readings_map_to_canonical_enum_values(pip_inverter):
    profile = DeviceProfile.load("litharv-4k2")
    adapter = ProfileAdapter(profile, transport=VoltronicTransport(
        profile, serial_port=pip_inverter.name), site=SITE, device_id="pip-1")
    readings = adapter.read()

    assert readings[("inverter.state", "main")] == "inverting"          # QMOD B
    assert readings[("inverter.output_priority", "main")] == "solar_battery"
    assert readings[("battery.soc", "main")] == 78


def test_voltronic_short_response_loses_points_not_the_device(pip_inverter):
    """Field counts vary between protocol revisions; a truncated frame must not fail the poll."""
    pip_inverter.RESPONSES = {**pip_inverter.RESPONSES, "QPIGS": "230.1 49.9 229.8"}
    profile = DeviceProfile.load("litharv-4k2")
    readings = VoltronicTransport(profile, serial_port=pip_inverter.name).read_all(profile.reads)

    assert ("battery.soc", "main") not in readings          # past the end of the short frame
    assert readings[("electrical.voltage", "grid")] == pytest.approx(230.1, abs=0.01)
    assert readings[("inverter.state", "main")] == "B"      # a different command, unaffected


# ---- pylontech console transport, against a fake battery on a pty ----

PWR_TABLE = """pwr
@
Power Volt   Curr   Tempr  Tlow   Thigh  Vlow   Vhigh  Base.St  Volt.St  Curr.St  Temp.St  Coulomb
1     49735  -1440  22000  20000  21000  3315   3348   Dischg   Normal   Normal   Normal   93%
2     49702  -1390  21800  20100  21200  3312   3339   Dischg   Normal   Normal   Normal   91%
Command completed successfully
$$
pylon>"""


class FakePylontech:
    """Answers `pwr` on a pty with the console's text table."""

    def __init__(self, table=PWR_TABLE):
        import os
        self.table = table
        self.master, self.slave = os.openpty()
        self.name = os.ttyname(self.slave)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        import os
        buf = b""
        while True:
            try:
                buf += os.read(self.master, 256)
            except OSError:
                return
            while b"\r" in buf:
                _cmd, _, buf = buf.partition(b"\r")
                os.write(self.master, self.table.encode("ascii"))


@pytest.fixture
def pylontech():
    return FakePylontech()


def test_pylontech_console_decodes_the_pwr_table(pylontech):
    from iotcore.profile import PylontechConsoleTransport

    profile = DeviceProfile.load("pylontech-console")
    adapter = ProfileAdapter(profile, transport=PylontechConsoleTransport(
        profile, serial_port=pylontech.name), site=SITE, device_id="bat-1")
    readings = adapter.read()
    approx = pytest.approx

    # the console reports milli-units; canonical wants V, A, degC
    assert readings[("battery.voltage", "main")] == approx(49.735, abs=0.001)
    assert readings[("battery.temperature", "main")] == approx(22.0, abs=0.01)
    assert readings[("battery.soc", "main")] == 93          # "93%" strips its sign
    # negative current is discharging, which is already the canonical convention
    assert readings[("battery.current", "main")] == approx(-1.44, abs=0.001)
    # cell spread: Vhigh - Vlow, the number that shows a pack ageing unevenly
    assert readings[("battery.cell_imbalance", "main")] == approx(0.033, abs=0.001)
    assert readings[("battery.state", "main")] == "discharging"


def test_pylontech_battery_declares_itself_as_storage(broker, observer, pylontech):
    """A bank publishing itself as a source would land in the wrong half of every energy
    rollup the historian computes."""
    from iotcore.profile import PylontechConsoleTransport

    obs = observer(f"ms/{SITE}/#")
    profile = DeviceProfile.load("pylontech-console")
    ProfileAdapter.poll_interval = 1.0
    adapter = ProfileAdapter(profile, transport=PylontechConsoleTransport(
        profile, serial_port=pylontech.name), site=SITE, device_id="bat-2")
    threading.Thread(target=adapter.run, daemon=True).start()

    assert wait_for(lambda: obs.env(f"ms/{SITE}/bat-2/main/battery.soc"), timeout=10)
    assert json.loads(obs.seen[f"ms/{SITE}/bat-2/$meta"])["role"] == "storage"
    assert obs.env(f"ms/{SITE}/bat-2/main/battery.soc")["src"] == "battery"


def test_pylontech_multi_pack_reads_the_selected_row(pylontech):
    """A bank-level SoC that hides one failing pack is exactly the number that makes an
    eight-hour promise wrong, so per-pack rows must be addressable."""
    from iotcore.profile import PylontechConsoleTransport

    profile = DeviceProfile.parse({
        "model": "t.bank", "transport": "pylontech-console", "device_class": "battery",
        "provenance": "a test fixture, deliberately not a real register map",
        "read": [
            {"metric": "battery.soc", "channel": "pack-1", "index": 12, "pack": 1},
            {"metric": "battery.soc", "channel": "pack-2", "index": 12, "pack": 2},
        ]})
    readings = PylontechConsoleTransport(
        profile, serial_port=pylontech.name).read_all(profile.reads)

    assert readings[("battery.soc", "pack-1")] == 93
    assert readings[("battery.soc", "pack-2")] == 91


def test_pylontech_console_is_read_only():
    """There is no command on this port that can change a battery setting, and the adapter
    must refuse rather than pretend."""
    from iotcore.profile import PylontechConsoleTransport, WriteSpec

    profile = DeviceProfile.load("pylontech-console")
    transport = PylontechConsoleTransport.__new__(PylontechConsoleTransport)
    with pytest.raises(CommandRefused):
        transport.write(WriteSpec(metric="battery.soc_floor"), 30)


# ---- identifying an unknown, badge-engineered device ----

def test_identify_ranks_the_profile_that_fits(modbus_inverter):
    """The practical problem this solves: a market full of badges (itel, Sako, Cworth,
    Haisic) that are almost always an OEM platform we already have a profile for."""
    from iotcore.profile import DeviceProfile, identify

    reference = DeviceProfile.load("modbus-reference")
    reference.status = "unverified"          # `reference` profiles are skipped by identify
    results = identify(tcp=f"localhost:{modbus_inverter}",
                       profiles=[reference, DeviceProfile.load("deye-sg04lp1")])

    assert results[0].profile.model == "reference.modbus-hybrid"
    assert results[0].score > 0.9
    assert results[0].plausible >= 15
    # the decoded values come back so a human can judge, not just a number
    assert results[0].readings[("battery.soc", "main")] == 78


def test_identify_scores_down_a_map_that_does_not_fit(modbus_inverter):
    """A wrong register map returns zeros and noise. It must not score like a right one."""
    from iotcore.profile import DeviceProfile, identify

    wrong = DeviceProfile.load("deye-sg04lp1")
    (only,) = identify(tcp=f"localhost:{modbus_inverter}", profiles=[wrong])
    assert only.score < 0.9


def test_identify_survives_a_device_that_does_not_answer():
    """Every profile is tried at its own baud rate and slave id, so failing to connect is a
    normal outcome, not an error — it must be reported, not raised."""
    from iotcore.profile import DeviceProfile, identify

    results = identify(tcp="localhost:1", profiles=[DeviceProfile.load("must-pv18")])
    assert results[0].score == 0.0
    assert results[0].error or results[0].checked == 0


def test_identify_ignores_non_modbus_profiles():
    """Voltronic and console profiles are found by --probe, not by a register sweep."""
    from iotcore.profile import DeviceProfile, identify

    results = identify(tcp="localhost:1", profiles=[
        DeviceProfile.load("voltronic-axpert"), DeviceProfile.load("pylontech-console")])
    assert results == []


def test_plausibility_bands_reject_nonsense():
    from iotcore.profile import _is_plausible

    assert _is_plausible("electrical.voltage", 230.1)
    assert not _is_plausible("electrical.voltage", 23010)      # missing a 0.1 scale
    assert _is_plausible("battery.soc", 78)
    assert not _is_plausible("battery.soc", 7800)
    assert _is_plausible("battery.power", -975)                # discharging is plausible
    assert _is_plausible("inverter.state", "inverting")        # a decoded enum always is
