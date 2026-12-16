"""The Arduino SDK (firmware/arduino/MicroscaleIoT) honors the same frozen contract as the
MicroPython one: its transport-free core is compiled for this PC, run, and every envelope,
descriptor and ack it prints is validated against the canonical JSON Schemas.

Needs a C++17 compiler and ArduinoJson 7 (headers only): set ARDUINOJSON_SRC to its src/
directory, or install it with the Arduino Library Manager. Skips otherwise.

ARDUINO_CLI=<path to arduino-cli> additionally compiles the examples for ESP32, S3 and C3
(slow, needs the esp32 core and ArduinoJson installed for arduino-cli)."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import jsonschema
import pytest

from conftest import ROOT

LIB = ROOT / "firmware" / "arduino" / "MicroscaleIoT"
SCHEMAS = ROOT / "schema" / "canonical"
ENVELOPE = json.loads((SCHEMAS / "reading.envelope.schema.json").read_text())
DESCRIPTOR = json.loads((SCHEMAS / "device-descriptor.schema.json").read_text())
ACK = json.loads((SCHEMAS / "command.envelope.schema.json").read_text())["$defs"]["ack"]


def _arduinojson() -> Path | None:
    candidates = [os.environ.get("ARDUINOJSON_SRC")]
    for base in [Path.home() / "Documents" / "Arduino" / "libraries",
                 Path.home() / "Arduino" / "libraries"]:
        candidates.append(str(base / "ArduinoJson" / "src"))
    for c in candidates:
        if c and (Path(c) / "ArduinoJson.h").exists():
            header = (Path(c) / "ArduinoJson" / "version.hpp")
            if header.exists() and "ARDUINOJSON_VERSION_MAJOR 7" in header.read_text():
                return Path(c)
    return None


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    cxx = shutil.which("c++") or shutil.which("g++") or shutil.which("clang++")
    aj = _arduinojson()
    if not cxx or not aj:
        pytest.skip("needs a C++ compiler and ArduinoJson 7 (set ARDUINOJSON_SRC)")
    exe = tmp_path_factory.mktemp("arduino") / "host_test"
    subprocess.run([cxx, "-std=c++17", "-Wall", "-Werror", f"-I{aj}", f"-I{LIB / 'src'}",
                    "-o", str(exe), str(LIB / "extras" / "test" / "host_test.cpp"),
                    str(LIB / "src" / "iotcore_model.cpp")], check=True)
    out = subprocess.run([str(exe)], check=True, capture_output=True, text=True).stdout
    return [json.loads(line) for line in out.splitlines()]


def test_every_behaviour_check_passes(run):
    checks = [r for r in run if r["kind"] == "check"]
    assert len(checks) >= 20
    failed = [f"{c['name']}: {c['detail']}" for c in checks if not c["ok"]]
    assert not failed, failed


def test_readings_are_canonical_envelopes(run):
    readings = [r for r in run if r["kind"] == "reading"]
    assert len(readings) >= 7
    for r in readings:
        jsonschema.validate(r["payload"], ENVELOPE)
        parts = r["topic"].split("/")
        assert parts[0] == "ms" and len(parts) == 5


def test_offline_readings_replay_as_stale_in_order(run):
    v = [r["payload"] for r in run if r["kind"] == "reading" and r["topic"].endswith("battery.voltage")]
    assert [p["seq"] for p in v] == sorted(p["seq"] for p in v)
    assert v[1].get("q") == "stale" and "q" not in v[0]


def test_descriptor_is_valid(run):
    (d,) = [r for r in run if r["kind"] == "descriptor"]
    jsonschema.validate(d["payload"], DESCRIPTOR)
    assert d["topic"].endswith("/$meta")
    assert d["payload"]["adapter"].startswith("fw-arduino@")


def test_acks_are_valid_and_the_answering_reading_carries_cid(run):
    acks = [r for r in run if r["kind"] == "ack"]
    assert len(acks) == 2
    for a in acks:
        jsonschema.validate(a["payload"], ACK)
    cids = [r["payload"].get("cid") for r in run if r["kind"] == "reading"]
    assert "c-42" in cids and "c-43" not in cids


def test_the_cpp_registry_is_in_sync_with_metrics_yaml():
    subprocess.run(["python", str(ROOT / "tools" / "gen_fw_registry.py"), "--check"], check=True)


@pytest.mark.skipif(not os.environ.get("ARDUINO_CLI"), reason="set ARDUINO_CLI to compile for boards")
@pytest.mark.parametrize("fqbn", ["esp32:esp32:esp32", "esp32:esp32:esp32s3", "esp32:esp32:esp32c3"])
@pytest.mark.parametrize("example", ["BatteryMonitor", "WiFiManagerKey"])
def test_examples_compile_for_esp32_boards(fqbn, example, tmp_path):
    cli = os.environ["ARDUINO_CLI"]
    subprocess.run([cli, "compile", "-b", fqbn, "--library", str(LIB), "--build-path", str(tmp_path),
                    str(LIB / "examples" / example)], check=True)
