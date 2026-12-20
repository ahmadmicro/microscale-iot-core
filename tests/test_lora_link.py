"""Microscale LoRa link frames (sdk/iotcore/lora.py, docs/lora-link.md): encryption, MIC,
metric ids, airtime and Europe's duty cycle. The C++ node library is checked against these
same bytes in tests/test_lora_arduino.py."""
import struct

import pytest
import yaml

from iotcore import lora, schema
from iotcore.lora import DOWN, UP, FrameError, NodeKeys, RadioParams, Reading

ROOT_KEY = bytes(range(16))
NODE = 0x1A2B3C4D


def keys():
    return NodeKeys.from_root(ROOT_KEY)


def test_a_frame_round_trips_and_the_payload_is_not_readable_on_air():
    readings = [Reading(lora.ID_OF["environment.temperature"], 1, 21.5),
                Reading(lora.ID_OF["device.relay"], 2, 1.0)]
    raw = lora.encode(UP, NODE, 7, keys(), readings, listening=True)
    assert len(raw) == lora.HEADER + 1 + 2 * lora.READING + lora.MIC_LEN
    assert raw[0] == 0x10 and struct.unpack_from("<II", raw, 1) == (NODE, 7)
    assert struct.pack("<f", 21.5) not in raw                  # encrypted
    f = lora.decode(raw, lambda n: keys() if n == NODE else None)
    assert (f.type, f.node_id, f.seq, f.listening) == (UP, NODE, 7, True)
    assert f.readings == readings and f.readings[0].metric == "environment.temperature"


def test_the_same_readings_encrypt_differently_at_each_seq():
    r = [Reading(44, 0, 20.0)]
    assert lora.encode(UP, NODE, 1, keys(), r)[9:] != lora.encode(UP, NODE, 2, keys(), r)[9:]
    assert lora.encode(UP, NODE, 1, keys(), r)[9:] != lora.encode(DOWN, NODE, 1, keys(), r)[9:]


@pytest.mark.parametrize("where", [0, 4, 6, 10, -1])
def test_a_changed_byte_or_a_wrong_key_is_refused(where):
    raw = bytearray(lora.encode(UP, NODE, 7, keys(), [Reading(44, 0, 21.5)]))
    raw[where] ^= 0x01
    with pytest.raises(FrameError):
        lora.decode(bytes(raw), lambda n: keys())
    good = lora.encode(UP, NODE, 7, keys(), [Reading(44, 0, 21.5)])
    with pytest.raises(FrameError, match="bad MIC"):
        lora.decode(good, lambda n: NodeKeys.from_root(bytes(16)))
    with pytest.raises(FrameError, match="not on this hub"):
        lora.decode(good, lambda n: None)


def test_frames_stay_inside_51_bytes():
    six = [Reading(44, i, float(i)) for i in range(lora.MAX_READINGS)]
    assert len(lora.encode(UP, NODE, 1, keys(), six)) <= lora.MAX_PAYLOAD
    with pytest.raises(FrameError):
        lora.encode(UP, NODE, 1, keys(), six + [Reading(44, 9, 0.0)])


def test_metric_ids_are_frozen_and_name_real_metrics():
    doc = yaml.safe_load(lora._IDS_PATH.read_text())["ids"]
    assert len(set(doc.values())) == len(doc), "a metric has two ids"
    assert 0 not in doc
    for i, m in doc.items():
        assert schema.is_metric(m), f"id {i}: {m} is not a canonical metric"
        assert schema.canonical_unit(m) not in ("text", "rgb-hex")
    # anchors: an id once flashed into a node can never change meaning
    assert lora.ID_OF["electrical.voltage"] == 1
    assert lora.ID_OF["environment.temperature"] == 44
    assert lora.ID_OF["device.relay"] == 69
    assert lora.ID_OF["device.battery"] == 72


def test_enums_and_bools_go_on_air_as_numbers():
    assert lora.to_wire("device.relay", "on") == 1.0
    assert lora.from_wire("device.relay", 0.0) == "off"
    assert lora.from_wire("environment.contact", 1.0) == "closed"
    assert lora.to_wire("environment.leak", True) == 1.0 and lora.from_wire("environment.leak", 1.0) is True
    with pytest.raises(FrameError):
        lora.from_wire("device.relay", 5.0)


def test_airtime_matches_semtechs_formula():
    assert RadioParams(sf=7).airtime_s(20) == pytest.approx(0.056576, abs=1e-6)
    assert RadioParams(sf=12).airtime_s(64) == pytest.approx(2.7935, abs=1e-3)   # LoRaWAN's worst case


def test_duty_cycle_keeps_a_node_to_one_percent_and_the_downlink_band_to_ten():
    dc = lora.DutyCycle()
    t = lora.UPLINK.airtime_s(34)
    assert dc.may_send(lora.UPLINK.freq_hz, 0.0)
    dc.sent(lora.UPLINK.freq_hz, 0.0, t)
    assert dc.wait_s(lora.UPLINK.freq_hz, 0.0) == pytest.approx(t * 100)
    assert not dc.may_send(868_300_000, t)      # same sub-band: also quiet
    assert dc.may_send(868_300_000, t * 100)
    assert dc.may_send(lora.DOWNLINK.freq_hz, t)  # another sub-band is free
    dc.sent(lora.DOWNLINK.freq_hz, 1.0, 0.2)
    assert dc.wait_s(lora.DOWNLINK.freq_hz, 1.0) == pytest.approx(2.0)
    # a node sending three readings at SF9 may do so about 140 times an hour
    assert 100 < lora.max_rate_per_hour(lora.UPLINK, lora.HEADER + 1 + 3 * lora.READING + lora.MIC_LEN) < 200
