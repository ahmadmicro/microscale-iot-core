"""
Inverter profile facade — ONE adapter, many inverters, each a YAML file.

A hybrid inverter is the single most valuable device on an energy site: it reports PV, battery,
grid and load in one place, and it holds the setpoints (grid-charge, charge current, output
priority) that are the highest-leverage actuators in the house. It is also the least
standardised — every vendor has its own register map, and several sell the same OEM platform
under different names.

So this is deliberately NOT a typed adapter per inverter. It is the path-B pattern the repo
already uses for Tasmota and Zigbee2MQTT, applied to inverters: one facade, one profile file
per family, and the next inverter is a file rather than a module.

    python -m adapters.inverter_bridge --profile deye-sg04lp1 --serial /dev/ttyUSB0 \
        --site habeeb-lagos --device inverter-01

Two transports cover most of the market:

    modbus-rtu     Deye, Sunsynk, SRNE, Growatt, most Chinese hybrids (also modbus-tcp
                   through an RS-485-to-Ethernet gateway)
    voltronic-pip  the Axpert/PIP text protocol ("QPIGS", or "^P00…" on protocol 18) —
                   Voltronic and the long tail of brands that rebadge it

Whatever the transport, a profile MUST produce the same canonical metrics, so the rest of the
stack never learns which inverter is installed. That obligation is enforced at load time:
unknown metrics, non-writable write targets and enum values outside the registry are load
errors, not runtime surprises.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import schema
from .adapter import Adapter, CommandRefused, Command, Point

PROFILE_DIR = Path(__file__).resolve().parents[2] / "adapters" / "inverter_profiles"
TRANSPORTS = ("modbus-rtu", "modbus-tcp", "voltronic-pip")


class ProfileError(ValueError):
    """A profile that would publish something the canonical contract cannot carry."""


# ── profile ───────────────────────────────────────────────────────────────────

@dataclass
class ReadSpec:
    metric: str
    channel: str = "main"
    source: str | None = None
    scale: float = 1.0
    map: dict[Any, str] | None = None       # raw -> canonical (enum points)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class WriteSpec:
    metric: str
    channel: str = "main"
    scale: float = 1.0
    map: dict[str, Any] | None = None       # canonical -> raw (enum points)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class InverterProfile:
    model: str
    transport: str
    status: str = "unverified"
    connection: dict[str, Any] = field(default_factory=dict)
    reads: list[ReadSpec] = field(default_factory=list)
    writes: list[WriteSpec] = field(default_factory=list)
    notes: str = ""

    @property
    def verified(self) -> bool:
        return self.status == "verified"

    @classmethod
    def load(cls, name_or_path: str | Path) -> InverterProfile:
        path = Path(name_or_path)
        if not path.exists():
            path = PROFILE_DIR / f"{name_or_path}.yaml"
        if not path.exists():
            raise ProfileError(f"no inverter profile {name_or_path!r} (looked in {PROFILE_DIR})")
        return cls.parse(yaml.safe_load(path.read_text()), origin=path.name)

    @classmethod
    def parse(cls, doc: dict[str, Any], *, origin: str = "<dict>") -> InverterProfile:
        def fail(msg: str) -> None:
            raise ProfileError(f"{origin}: {msg}")

        for required in ("model", "transport"):
            if not doc.get(required):
                fail(f"missing {required!r}")
        transport = doc["transport"]
        if transport not in TRANSPORTS:
            fail(f"unknown transport {transport!r} (expected one of {list(TRANSPORTS)})")

        # Named enum maps are declared ONCE and referenced by both read and write, so a
        # read-back can never disagree with what a write meant.
        maps: dict[str, dict[str, Any]] = doc.get("maps") or {}

        def resolve(row: dict[str, Any], metric: str, *, forward: bool) -> dict | None:
            ref = row.get("map")
            if ref is None:
                return None
            table = maps.get(ref) if isinstance(ref, str) else ref
            if table is None:
                fail(f"{metric}: map {ref!r} is not declared under `maps`")
            allowed = schema.enum_values(metric)
            if allowed is not None:
                unknown = [v for v in table if v not in allowed]
                if unknown:
                    fail(f"{metric}: map values {unknown} are not in the registry enum {allowed}")
            # `maps` is written canonical -> raw; a read needs it the other way round
            return dict(table) if forward else {raw: canon for canon, raw in table.items()}

        reads: list[ReadSpec] = []
        seen: set[tuple[str, str]] = set()
        for row in doc.get("read") or []:
            metric = row.get("metric")
            if not schema.is_metric(metric):
                fail(f"read: {metric!r} is not a canonical metric")
            channel = row.get("channel", "main")
            if (metric, channel) in seen:
                fail(f"read: duplicate point {metric} on channel {channel}")
            seen.add((metric, channel))
            source = row.get("source")
            if source is not None and source not in schema._VALID_SOURCE:
                fail(f"{metric}: invalid source {source!r}")
            reads.append(ReadSpec(
                metric=metric, channel=channel, source=source,
                scale=float(row.get("scale", 1)),
                map=resolve(row, metric, forward=False),
                extra={k: v for k, v in row.items()
                       if k not in ("metric", "channel", "source", "scale", "map")},
            ))

        writes: list[WriteSpec] = []
        for row in doc.get("write") or []:
            metric = row.get("metric")
            if not schema.is_metric(metric):
                fail(f"write: {metric!r} is not a canonical metric")
            if not schema.is_writable(metric):
                fail(f"write: {metric!r} is not writable in the registry")
            writes.append(WriteSpec(
                metric=metric, channel=row.get("channel", "main"),
                scale=float(row.get("scale", 1)),
                map=resolve(row, metric, forward=True),
                extra={k: v for k, v in row.items()
                       if k not in ("metric", "channel", "scale", "map")},
            ))

        profile = cls(
            model=doc["model"], transport=transport,
            status=doc.get("status", "unverified"),
            connection=doc.get("connection") or {},
            reads=reads, writes=writes, notes=doc.get("notes", ""),
        )
        profile._check_transport_fields(fail)
        return profile

    def _check_transport_fields(self, fail) -> None:  # noqa: ANN001
        """Each transport needs different addressing; catch a missing one at load."""
        if self.transport.startswith("modbus"):
            for spec in (*self.reads, *self.writes):
                if "register" not in spec.extra:
                    fail(f"{spec.metric}: modbus profiles need a `register`")
        else:  # voltronic-pip
            for spec in self.reads:
                if "command" not in spec.extra or "index" not in spec.extra:
                    fail(f"{spec.metric}: voltronic reads need `command` and `index`")
            for spec in self.writes:
                if "command" not in spec.extra:
                    fail(f"{spec.metric}: voltronic writes need a `command` template")


# ── transports ────────────────────────────────────────────────────────────────

class ModbusTransport:
    """Holding registers over RTU (serial) or TCP (an RS-485-to-Ethernet gateway)."""

    def __init__(self, profile: InverterProfile, *, serial_port: str | None = None,
                 tcp: str | None = None, unit: int | None = None):
        from .modbus import decode, encode, word_count
        self._decode, self._encode, self._words = decode, encode, word_count
        conn = profile.connection
        self.unit = unit if unit is not None else int(conn.get("unit", 1))
        if tcp:
            from pymodbus.client import ModbusTcpClient
            host, _, port = tcp.partition(":")
            self._mb = ModbusTcpClient(host, port=int(port or 502))
        else:
            from pymodbus.client import ModbusSerialClient
            self._mb = ModbusSerialClient(
                port=serial_port, baudrate=int(conn.get("baudrate", 9600)),
                parity=conn.get("parity", "N"), stopbits=int(conn.get("stopbits", 1)),
                bytesize=8)

    def connect(self) -> bool:
        return self._mb.connected or self._mb.connect()

    def read_all(self, reads: list[ReadSpec]) -> dict[tuple[str, str], Any]:
        out: dict[tuple[str, str], Any] = {}
        for spec in reads:
            vtype = spec.extra.get("type", "uint16")
            rr = self._mb.read_holding_registers(
                address=spec.extra["register"], count=self._words(vtype), slave=self.unit)
            if rr.isError():
                continue
            out[(spec.metric, spec.channel)] = self._decode(rr.registers, vtype)
        return out

    def write(self, spec: WriteSpec, raw: Any) -> None:
        vtype = spec.extra.get("type", "uint16")
        words = self._encode(raw, vtype)
        result = (self._mb.write_register(address=spec.extra["register"], value=words[0],
                                          slave=self.unit) if len(words) == 1 else
                  self._mb.write_registers(address=spec.extra["register"], values=words,
                                           slave=self.unit))
        if result.isError():
            raise CommandRefused("device_error")


class VoltronicTransport:
    """The Axpert/PIP text protocol: `<CMD><CRC16-XMODEM><CR>`, answered with
    `(<space-separated fields><CRC><CR>`. One serial round-trip per command, so a profile
    groups its fields by command and each command is issued once per poll."""

    def __init__(self, profile: InverterProfile, *, serial_port: str, **_: Any):
        import serial
        conn = profile.connection
        self._port = serial.Serial(
            port=serial_port, baudrate=int(conn.get("baudrate", 2400)),
            bytesize=8, parity="N", stopbits=1,
            timeout=float(conn.get("timeout", 2.0)))

    @staticmethod
    def crc16(payload: bytes) -> bytes:
        crc = 0
        for byte in payload:
            crc ^= byte << 8
            for _ in range(8):
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
        # the protocol escapes bytes that would be read as control characters
        out = bytes([(crc >> 8) & 0xFF, crc & 0xFF])
        return bytes(b + 1 if b in (0x0A, 0x0D, 0x28) else b for b in out)

    def connect(self) -> bool:
        return bool(self._port.is_open or self._port.open() or True)

    def query(self, cmd: str) -> list[str] | None:
        frame = cmd.encode("ascii")
        self._port.reset_input_buffer()
        self._port.write(frame + self.crc16(frame) + b"\r")
        raw = self._port.read_until(b"\r")
        if not raw.startswith(b"("):
            return None
        body = raw[1:].rstrip(b"\r")[:-2]        # drop the trailing CRC
        text = body.decode("ascii", errors="replace").strip()
        if text.startswith("NAK"):
            return None
        return text.split()

    def read_all(self, reads: list[ReadSpec]) -> dict[tuple[str, str], Any]:
        by_command: dict[str, list[ReadSpec]] = {}
        for spec in reads:
            by_command.setdefault(spec.extra["command"], []).append(spec)

        out: dict[tuple[str, str], Any] = {}
        for cmd, specs in by_command.items():
            fields = self.query(cmd)
            if fields is None:
                continue
            for spec in specs:
                index = spec.extra["index"]
                if index >= len(fields):
                    continue                      # short response: a protocol variant
                token = fields[index]
                if spec.map is not None:
                    out[(spec.metric, spec.channel)] = token
                    continue
                try:
                    value = float(token)
                    # This family reports charge and discharge current as two positive
                    # fields; canonical battery.current is one signed number, so a profile
                    # says which field to subtract rather than publishing both.
                    minus = spec.extra.get("minus_index")
                    if minus is not None and minus < len(fields):
                        value -= float(fields[minus])
                except ValueError:
                    continue
                out[(spec.metric, spec.channel)] = value
        return out

    def write(self, spec: WriteSpec, raw: Any) -> None:
        if isinstance(raw, float) and raw.is_integer():
            raw = int(raw)                        # so a template can use {raw:03d}
        if self.query(spec.extra["command"].format(raw=raw, value=raw)) is None:
            raise CommandRefused("device_error")


# ── the adapter ───────────────────────────────────────────────────────────────

class InverterAdapter(Adapter):
    """Publishes a profile's reads as canonical points and its writes as commands.

    Reads and writes are validated against the registry when the profile loads, so by the
    time a value reaches this class it is already known to be expressible. What remains here
    is the runtime contract: scale, map, and — for writes — read the setpoint back so the
    state published is CONFIRMED rather than assumed.
    """

    role = "source"
    poll_interval = 5.0

    def __init__(self, profile: InverterProfile, *, serial_port: str | None = None,
                 tcp: str | None = None, unit: int | None = None,
                 transport: Any = None, **kw: Any):
        self.profile = profile
        self.model = profile.model
        self.points = [Point(metric=s.metric, channel=s.channel, source=s.source)
                       for s in profile.reads]
        self.commands = [Command(metric=s.metric, channel=s.channel) for s in profile.writes]
        self._writes = {(s.metric, s.channel): s for s in profile.writes}
        super().__init__(**kw)
        if transport is not None:                       # injected in tests
            self._t = transport
        elif profile.transport.startswith("modbus"):
            self._t = ModbusTransport(profile, serial_port=serial_port, tcp=tcp, unit=unit)
        else:
            self._t = VoltronicTransport(profile, serial_port=serial_port)

    def _descriptor(self) -> dict[str, Any]:
        desc = super()._descriptor()
        desc["adapter"] = f"inverter.{self.profile.model}@0.1"
        return desc

    # ---- reads ----
    def read(self) -> dict[Any, Any]:
        if not self._t.connect():
            return {}
        raw = self._t.read_all(self.profile.reads)
        out: dict[Any, Any] = {}
        for spec in self.profile.reads:
            if (spec.metric, spec.channel) not in raw:
                continue
            value = self._to_canonical(spec, raw[(spec.metric, spec.channel)])
            if value is not None:
                out[(spec.metric, spec.channel)] = value
        return out

    @staticmethod
    def _map_lookup(table: dict[Any, str], value: Any) -> str | None:
        """Find a mapped value however the transport spelled it. Modbus hands back the
        register as an int, the PIP protocol hands back a zero-padded token like "02", and
        a profile may key its map either way — so all three have to agree here."""
        for key in (value, str(value)):
            if key in table:
                return table[key]
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError):
            return None
        return table.get(number, table.get(str(number)))

    @classmethod
    def _to_canonical(cls, spec: ReadSpec, value: Any) -> Any:
        if spec.map is not None:
            return cls._map_lookup(spec.map, value)
        scaled = value * spec.scale
        if schema.canonical_unit(spec.metric) == "bool":
            return bool(scaled)
        return scaled

    # ---- writes ----
    def on_command(self, metric: str, value: Any, channel: str = "main") -> None:
        spec = self._writes.get((metric, channel)) or self._writes.get((metric, "main"))
        if spec is None:
            raise CommandRefused("not_writable")
        try:
            schema._check_commanded_value(metric, value)
        except schema.SchemaError:
            raise CommandRefused("out_of_range") from None
        raw = spec.map[value] if spec.map is not None else value / spec.scale
        limits = self.constraints.get(metric, {})
        if spec.map is None and isinstance(raw, (int, float)):
            if ("min" in limits and raw < limits["min"]) or \
               ("max" in limits and raw > limits["max"]):
                raise CommandRefused("out_of_range")
        self._t.write(spec, raw)
        self._pending = (spec, value)

    def on_command_state(self, metric: str, value: Any) -> Any:
        """Read the setpoint back before echoing it. An inverter that silently clamps or
        ignores a write is common enough that an optimistic echo would make the historian
        disagree with the hardware."""
        spec, commanded = getattr(self, "_pending", (None, value))
        if spec is None:
            return value
        readback = next((r for r in self.profile.reads
                         if (r.metric, r.channel) == (spec.metric, spec.channel)), None)
        if readback is None:
            return commanded                       # write-only point: nothing to confirm with
        time.sleep(float(self.profile.connection.get("write_settle_s", 0.3)))
        raw = self._t.read_all([readback])
        if (readback.metric, readback.channel) not in raw:
            raise CommandRefused("unreachable")
        return self._to_canonical(readback, raw[(readback.metric, readback.channel)])
