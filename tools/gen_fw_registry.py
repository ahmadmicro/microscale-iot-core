"""Generate the firmware metric registries from metrics.yaml.

Devices can't parse YAML, so the canonical registry compiles to a frozen table each firmware
SDK includes: a dict for MicroPython, a const array for the Arduino library. Re-run after any
registry change (a schema MINOR bump); tests/test_firmware.py and tests/test_arduino_sdk.py
fail if a committed file drifts from metrics.yaml.

    python tools/gen_fw_registry.py            # rewrites both registries
    python tools/gen_fw_registry.py --check    # CI: fail if either is out of date
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "firmware" / "micropython" / "iotcore_registry.py"
OUT_CPP = ROOT / "firmware" / "arduino" / "MicroscaleIoT" / "src" / "iotcore_registry.h"
OUT_LORA = ROOT / "firmware" / "arduino" / "MicroscaleLoRa" / "src" / "ms_lora_ids.h"


def _doc() -> dict:
    return yaml.safe_load((ROOT / "schema" / "canonical" / "metrics.yaml").read_text())


def generate() -> str:
    doc = _doc()
    lines = [
        "# GENERATED from schema/canonical/metrics.yaml v%s by tools/gen_fw_registry.py" % doc["version"],
        "# Do not edit — re-run the generator after a registry change.",
        'VERSION = "%s"' % doc["version"],
        "# metric: (canonical unit, writable)",
        "METRICS = {",
    ]
    for metric, m in doc["metrics"].items():
        lines.append('    "%s": ("%s", %s),' % (metric, m["unit"], bool(m.get("writable", False))))
    lines.append("}")
    return "\n".join(lines) + "\n"


def _value_type(unit: str) -> str:
    # what a reading's `v` must be: the C++ SDK checks this at publish time
    if unit == "bool":
        return "IOT_BOOL"
    if unit in ("enum", "text"):
        return "IOT_STRING"
    return "IOT_NUMBER"


def generate_cpp() -> str:
    doc = _doc()
    lines = [
        "// GENERATED from schema/canonical/metrics.yaml v%s by tools/gen_fw_registry.py" % doc["version"],
        "// Do not edit - re-run the generator after a registry change.",
        "#pragma once",
        "",
        "namespace iotcore {",
        "",
        'static const char* const REGISTRY_VERSION = "%s";' % doc["version"],
        "",
        "enum ValueType { IOT_NUMBER, IOT_BOOL, IOT_STRING };",
        "",
        "struct MetricInfo {",
        "  const char* name;",
        "  const char* unit;      // canonical UCUM unit, sent as `u`",
        "  bool writable;         // may be commanded through <point>/cmd",
        "  ValueType type;        // what `v` must be",
        "  const char* enums;     // allowed values for enum metrics, '|'-separated; nullptr otherwise",
        "};",
        "",
        "static const MetricInfo METRICS[] = {",
    ]
    for metric, m in doc["metrics"].items():
        enums = m.get("enum")
        enum_c = '"%s"' % "|".join(str(e) for e in enums) if enums else "nullptr"
        lines.append('  {"%s", "%s", %s, %s, %s},' % (
            metric, m["unit"], "true" if m.get("writable") else "false",
            _value_type(str(m["unit"])), enum_c))
    lines += [
        "};",
        "static const unsigned METRIC_COUNT = sizeof(METRICS) / sizeof(METRICS[0]);",
        "",
        "}  // namespace iotcore",
    ]
    return "\n".join(lines) + "\n"


def generate_lora() -> str:
    """The LoRa link's one-byte metric ids (schema/canonical/lora-ids.yaml) as C defines,
    with each enum's values in the order their index goes on air."""
    doc = _doc()
    ids = yaml.safe_load((ROOT / "schema" / "canonical" / "lora-ids.yaml").read_text())["ids"]
    lines = [
        "// GENERATED from schema/canonical/lora-ids.yaml by tools/gen_fw_registry.py",
        "// Do not edit - re-run the generator. An id never changes meaning (docs/lora-link.md).",
        "#pragma once",
        "",
    ]
    for i, metric in sorted(ids.items()):
        m = doc["metrics"][metric]
        name = "MS_LORA_" + metric.upper().replace(".", "_")
        note = ""
        if m.get("enum"):
            note = "  // " + ", ".join(f"{k} = {v}" for k, v in enumerate(m["enum"]))
        elif m["unit"] == "bool":
            note = "  // 0 = false, 1 = true"
        lines.append(f"#define {name} {i}{note}")
    return "\n".join(lines) + "\n"


def main() -> None:
    outputs = [(OUT, generate()), (OUT_CPP, generate_cpp()), (OUT_LORA, generate_lora())]
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        stale = [str(p) for p, text in outputs if not p.exists() or p.read_text() != text]
        if stale:
            raise SystemExit(f"out of date: {', '.join(stale)} — run: python tools/gen_fw_registry.py")
        print("registries in sync")
        return
    for path, text in outputs:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
