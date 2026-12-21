"""The LoRa node library (firmware/arduino/MicroscaleLoRa) puts the same bytes on air as the hub
expects: its core is built for this PC and checked against FIPS-197, RFC 4493 and the hub's
own Python (sdk/iotcore/lora.py). Needs a C++17 compiler; skips otherwise."""
import re
import shutil
import subprocess

import pytest

from conftest import ROOT
from iotcore import lora
from iotcore.lora import DOWN, NodeKeys, Reading

LIB = ROOT / "firmware" / "arduino" / "MicroscaleLoRa"
CXX = shutil.which("c++") or shutil.which("g++") or shutil.which("clang++")


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    if not CXX:
        pytest.skip("no C++ compiler")
    exe = tmp_path_factory.mktemp("lora") / "host_test"
    subprocess.run([CXX, "-std=c++17", "-Wall", "-Wextra", "-Werror", "-I", str(LIB / "src"),
                    str(LIB / "extras" / "host_test.cpp"), str(LIB / "src" / "ms_lora_core.cpp"),
                    "-o", str(exe)], check=True)

    def go(*args):
        out = subprocess.run([str(exe), *args], check=True, capture_output=True, text=True).stdout
        return {line.split(" ", 1)[0]: line.split(" ", 1)[1] for line in out.splitlines()}
    return go


def test_aes_and_cmac_match_the_published_vectors(run):
    out = run()
    assert out["fips197"] == "69c4e0d86a7b0430d8cdb78070b4c55a"
    assert out["cmac0"] == "bb1d6929e95937287fa37d129b756746"
    assert out["cmac16"] == "070a16b46b4d4144f79bdd9dd04a287c"
    assert out["cmac40"] == "dfa66747de9ae63030ca32611497c827"
    assert out["cmac64"] == "51f0bebf7e3b9d92fc49741779363cfe"


def test_uplink_and_downlink_agree_with_the_hub(run):
    keys = NodeKeys.from_root(bytes(range(16)))
    expected = lora.encode(lora.UP, 0x1A2B3C4D, 7, keys,
                           [Reading(44, 1, 21.5), Reading(69, 2, 1.0)], listening=True)
    down = lora.encode(DOWN, 0x1A2B3C4D, 3, keys, [Reading(69, 2, 0.0), Reading(44, 0, -4.25)],
                       flags=lora.F_MORE)
    out = run(down.hex())
    assert out["uplink"] == expected.hex()
    assert out["downlink"] == "2 seq 3 flags 1 69/2/0 44/0/-4.25"
    assert out["tampered"] == "-1"


def test_airtime_and_duty_cycle_agree_with_the_hub(run):
    out = run()
    ms = [int(x) for x in out["airtime"].split()]
    for got, (sf, n) in zip(ms, [(7, 20), (12, 64), (9, 34)]):
        assert got == pytest.approx(lora.RadioParams(sf=sf).airtime_s(n) * 1000, abs=1)
    assert out["offtime"] == "24453 2223 1"          # 1 %, 10 %, and outside EU868: never


def test_radio_calls_go_through_the_hz_layer():
    """RadioLib 8 takes Hz as integers where 7 took MHz as floats, and a float still compiles
    against 8 (868.1 becomes 868 Hz). Only ms_lora_radio.h may call these directly."""
    direct = re.compile(r"\b(?:radio_?)\s*\.\s*(?:begin|setFrequency|setBandwidth|setPacketReceivedAction|"
                        r"clearPacketReceivedAction|setIrqAction|clearIrqAction)\s*\(")
    found = []
    for path in [*LIB.glob("src/*"), *LIB.glob("examples/*/*.ino")]:
        if path.name == "ms_lora_radio.h":
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if direct.search(line.split("//")[0]):
                found.append(f"{path.relative_to(LIB)}:{n}: {line.strip()}")
    assert not found, "call these through mslora::radio* (src/ms_lora_radio.h):\n" + "\n".join(found)
    # and the band constants are whole Hz
    header = (LIB / "src" / "MicroscaleLoRa.h").read_text()
    for name in ("UPLINK_HZ", "DOWNLINK_HZ", "BW_HZ"):
        for value in re.findall(rf"#define MSLORA_{name} (\S+)", header):
            assert re.fullmatch(r"\d+UL", value), f"MSLORA_{name} {value} is not whole Hz"
