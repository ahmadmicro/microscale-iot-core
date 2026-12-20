"""Microscale LoRa link (docs/lora-link.md): frames, per-node keys, airtime and duty cycle.

The node side is firmware/arduino/MicroscaleLoRa (C++); both must produce the same bytes, and
tests/test_lora_link.py checks the C++ against this module.

    k = NodeKeys.from_root(root_key)
    raw = encode(UP, node_id, seq, k, [Reading(44, 0, 21.5)], listening=True)
    frame = decode(raw, lambda node_id: keys_for(node_id))     # raises FrameError

Frame (all integers little-endian):

    | 0x10|type (1) | node id (4) | seq (4) | encrypted payload | MIC (4) |

    payload = flags (1) + n x [ metric id (1) | channel (1) | value float32 (4) ]

type 0 is an uplink (node -> hub), 1 a downlink (hub -> node). Encryption is AES-128 CTR and
the MIC is the first 4 bytes of AES-CMAC over B0 + header + ciphertext: LoRaWAN's construction,
with the two session keys derived from one root key per node.
"""
from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import yaml
from cryptography.hazmat.primitives import cmac
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from iotcore import schema

VERSION = 1
UP, DOWN = 0, 1
HEADER = 9          # version/type + node id + seq
MIC_LEN = 4
READING = 6         # metric id + channel + float32
MAX_PAYLOAD = 51    # bytes of LoRa payload we allow (EU868 SF9-SF12 limit for LoRaWAN is 51)
MAX_READINGS = (MAX_PAYLOAD - HEADER - MIC_LEN - 1) // READING      # 6

# flags byte
F_LISTENING = 0x01  # uplink: the node opens its receive window after this frame
F_MORE = 0x01       # downlink: more commands wait for the next window

_IDS_PATH = Path(__file__).resolve().parents[2] / "schema" / "canonical" / "lora-ids.yaml"


class FrameError(ValueError):
    pass


# ---- metric ids ----
def _load_ids() -> dict[int, str]:
    ids = {int(k): str(v) for k, v in yaml.safe_load(_IDS_PATH.read_text())["ids"].items()}
    return ids


METRIC_OF: dict[int, str] = _load_ids()
ID_OF: dict[str, int] = {m: i for i, m in METRIC_OF.items()}


def to_wire(metric: str, value) -> float:  # noqa: ANN001
    """A canonical value as the float on air: an enum is its index, a bool 0/1."""
    enum = schema.enum_values(metric)
    if enum is not None:
        if value not in enum:
            raise FrameError(f"{metric}: {value!r} is not one of {enum}")
        return float(enum.index(value))
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    return float(value)


def from_wire(metric: str, v: float):  # noqa: ANN201
    enum = schema.enum_values(metric)
    if enum is not None:
        i = int(round(v))
        if not 0 <= i < len(enum):
            raise FrameError(f"{metric}: index {i} is outside {enum}")
        return enum[i]
    if schema.canonical_unit(metric) == "bool":
        return bool(round(v))
    return v


# ---- keys and crypto ----
def _aes_block(key: bytes, block: bytes) -> bytes:
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(block) + enc.finalize()


@dataclass(frozen=True)
class NodeKeys:
    enc: bytes
    mic: bytes

    @classmethod
    def from_root(cls, root: bytes) -> "NodeKeys":
        if len(root) != 16:
            raise ValueError("a node key is 16 bytes")
        return cls(enc=_aes_block(root, b"\x01" + bytes(15)), mic=_aes_block(root, b"\x02" + bytes(15)))


def _ctr(keys: NodeKeys, direction: int, node_id: int, seq: int, data: bytes) -> bytes:
    out = bytearray()
    for i in range(math.ceil(len(data) / 16)):
        a = b"\x01" + bytes(4) + bytes([direction]) + struct.pack("<II", node_id, seq) + b"\x00" + bytes([i + 1])
        s = _aes_block(keys.enc, a)
        chunk = data[16 * i:16 * i + 16]
        out += bytes(x ^ y for x, y in zip(chunk, s))
    return bytes(out)


def _mic(keys: NodeKeys, direction: int, node_id: int, seq: int, msg: bytes) -> bytes:
    b0 = b"\x49" + bytes(4) + bytes([direction]) + struct.pack("<II", node_id, seq) + b"\x00" + bytes([len(msg)])
    c = cmac.CMAC(algorithms.AES(keys.mic))
    c.update(b0 + msg)
    return c.finalize()[:MIC_LEN]


# ---- frames ----
@dataclass(frozen=True)
class Reading:
    metric_id: int
    channel: int
    value: float

    @property
    def metric(self) -> str | None:
        return METRIC_OF.get(self.metric_id)


@dataclass
class Frame:
    type: int
    node_id: int
    seq: int
    flags: int
    readings: list[Reading] = field(default_factory=list)

    @property
    def listening(self) -> bool:
        return bool(self.flags & F_LISTENING)


def encode(ftype: int, node_id: int, seq: int, keys: NodeKeys, readings: list[Reading],
           *, flags: int = 0, listening: bool = False) -> bytes:
    if len(readings) > MAX_READINGS:
        raise FrameError(f"at most {MAX_READINGS} readings fit in one frame")
    if listening:
        flags |= F_LISTENING
    plain = bytes([flags]) + b"".join(
        struct.pack("<BBf", r.metric_id, r.channel, r.value) for r in readings)
    header = bytes([(VERSION << 4) | ftype]) + struct.pack("<II", node_id, seq)
    body = header + _ctr(keys, ftype, node_id, seq, plain)
    return body + _mic(keys, ftype, node_id, seq, body)


def peek(raw: bytes) -> tuple[int, int, int]:
    """(type, node id, seq) without checking anything: to find the node's key."""
    if len(raw) < HEADER + 1 + MIC_LEN:
        raise FrameError(f"{len(raw)} bytes is too short for a frame")
    if raw[0] >> 4 != VERSION:
        raise FrameError(f"frame version {raw[0] >> 4}, this hub speaks {VERSION}")
    node_id, seq = struct.unpack_from("<II", raw, 1)
    return raw[0] & 0x0F, node_id, seq


def decode(raw: bytes, keys_for: Callable[[int], NodeKeys | None]) -> Frame:
    """Check the MIC, then decrypt. Raises FrameError for anything not from a known node.
    Replays (seq not above the last one) are the caller's check: it holds the counters."""
    ftype, node_id, seq = peek(raw)
    if ftype not in (UP, DOWN):
        raise FrameError(f"unknown frame type {ftype}")
    keys = keys_for(node_id)
    if keys is None:
        raise FrameError(f"node {node_id:08x} is not on this hub")
    body, mic = raw[:-MIC_LEN], raw[-MIC_LEN:]
    if _mic(keys, ftype, node_id, seq, body) != mic:
        raise FrameError(f"node {node_id:08x}: bad MIC (wrong key, or the frame was changed)")
    plain = _ctr(keys, ftype, node_id, seq, body[HEADER:])
    if (len(plain) - 1) % READING:
        raise FrameError(f"node {node_id:08x}: payload of {len(plain)} bytes is not whole readings")
    readings = [Reading(*struct.unpack_from("<BBf", plain, 1 + READING * i))
                for i in range((len(plain) - 1) // READING)]
    return Frame(ftype, node_id, seq, plain[0], readings)


# ---- airtime and duty cycle (EU868) ----
@dataclass(frozen=True)
class RadioParams:
    freq_hz: int = 868_100_000
    sf: int = 9
    bw_hz: int = 125_000
    cr: int = 1             # 4/5
    preamble: int = 8
    power_dbm: int = 14     # 25 mW e.r.p. (g1) with an antenna of 2 dBi or less

    def airtime_s(self, payload_len: int) -> float:
        """Semtech AN1200.13: explicit header, CRC on."""
        tsym = (2 ** self.sf) / self.bw_hz
        de = 1 if tsym > 0.016 else 0
        n = 8 + max(math.ceil((8 * payload_len - 4 * self.sf + 28 + 16) / (4 * (self.sf - 2 * de)))
                    * (self.cr + 4), 0)
        return (self.preamble + 4.25) * tsym + n * tsym


# EU868 sub-bands we use: (low Hz, high Hz, duty cycle, max e.r.p. dBm)
SUB_BANDS = [
    (868_000_000, 868_600_000, 0.01, 14),    # g1: uplinks (868.1 / 868.3 / 868.5)
    (869_400_000, 869_650_000, 0.10, 27),    # g3: downlinks (869.525, LoRaWAN's RX2)
    (863_000_000, 868_000_000, 0.001, 14),
    (868_700_000, 869_200_000, 0.001, 14),
    (869_700_000, 870_000_000, 0.01, 14),
    (433_050_000, 434_790_000, 0.10, 10),    # 433 MHz SRD: 10 mW e.r.p. only (Ra-01)
]
UPLINK = RadioParams()
DOWNLINK = RadioParams(freq_hz=869_525_000, power_dbm=14)
# band -> (uplink, downlink); a hub's modem and its nodes must be on the same band
BANDS = {
    868: (UPLINK, DOWNLINK),
    433: (RadioParams(freq_hz=433_175_000, power_dbm=10), RadioParams(freq_hz=434_665_000, power_dbm=10)),
}
RX_DELAY_S = 1.0          # the node listens on DOWNLINK this long after its uplink ends


def sub_band(freq_hz: int) -> tuple[int, int, float, int]:
    for b in SUB_BANDS:
        if b[0] <= freq_hz < b[1]:
            return b
    raise ValueError(f"{freq_hz} Hz is outside the bands we may use (EU868, 433 MHz SRD)")


class DutyCycle:
    """Europe's duty-cycle rule as LoRaWAN stacks apply it: after a transmission of T seconds
    in a sub-band with duty cycle d, that sub-band stays quiet for T * (1/d - 1)."""

    def __init__(self) -> None:
        self._free_at: dict[tuple[int, int], float] = {}

    def wait_s(self, freq_hz: int, now: float) -> float:
        b = sub_band(freq_hz)
        return max(0.0, self._free_at.get(b[:2], 0.0) - now)

    def may_send(self, freq_hz: int, now: float) -> bool:
        return self.wait_s(freq_hz, now) == 0.0

    def sent(self, freq_hz: int, start: float, airtime_s: float) -> None:
        b = sub_band(freq_hz)
        self._free_at[b[:2]] = start + airtime_s / b[2]       # T + T*(1/d - 1)


def max_rate_per_hour(params: RadioParams, payload_len: int) -> int:
    """How many frames of this size one node may send an hour in its sub-band."""
    return int(3600 * sub_band(params.freq_hz)[2] // params.airtime_s(payload_len))


def child_address(node_id: int) -> str:
    return f"0x{node_id:08x}"
