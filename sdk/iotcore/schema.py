"""
Canonical schema access — the single source of truth for units/kinds and envelope construction.

Everything an adapter publishes goes through `build_envelope`, so the canonical unit is enforced
in one place. Loads the metric registry from schema/canonical/metrics.yaml.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import yaml

_REGISTRY_PATH = Path(__file__).resolve().parents[2] / "schema" / "canonical" / "metrics.yaml"

_VALID_QUALITY = {"good", "stale", "estimated", "bad", "simulated"}
_VALID_SOURCE = {"grid", "generator", "solar", "battery", "unknown"}
_VALID_MEDIUM = {"water", "gas", "steam", "air"}


class SchemaError(ValueError):
    pass


def _load_registry() -> tuple[dict[str, Any], str]:
    with _REGISTRY_PATH.open() as fh:
        doc = yaml.safe_load(fh)
    return dict(doc["metrics"]), str(doc["version"])


_METRICS, SCHEMA_VERSION = _load_registry()   # version comes FROM the registry, never a second copy


def is_metric(metric: str) -> bool:
    return metric in _METRICS


def canonical_unit(metric: str) -> str:
    _require(metric)
    return str(_METRICS[metric]["unit"])


def kind(metric: str) -> str:
    _require(metric)
    return str(_METRICS[metric]["kind"])


def is_writable(metric: str) -> bool:
    _require(metric)
    return bool(_METRICS[metric].get("writable", False))


def category(metric: str) -> str:
    _require(metric)
    return str(_METRICS[metric].get("category", metric.partition(".")[0]))


def enum_values(metric: str) -> list[str] | None:
    """The permitted values for an enum-valued metric, or None if it isn't one."""
    _require(metric)
    values = _METRICS[metric].get("enum")
    return list(values) if values else None


def value_range(metric: str) -> tuple[float, float] | None:
    _require(metric)
    rng = _METRICS[metric].get("range")
    return (rng[0], rng[1]) if rng else None


def _require(metric: str) -> None:
    if metric not in _METRICS:
        raise SchemaError(f"unknown canonical metric: {metric!r} (not in metrics.yaml)")


def build_envelope(
    metric: str,
    value: Any,
    *,
    t_ms: int | None = None,
    quality: str = "good",
    source: str | None = None,
    medium: str | None = None,
    seq: int | None = None,
    cid: str | None = None,
    include_unit: bool = True,
) -> dict[str, Any]:
    """Build a reading-envelope dict (validated against reading.envelope.schema.json shape).

    `cid` attributes this reading to the command that caused it — set it when publishing a
    state change in response to a /cmd, so a controller can match effect to instruction.
    """
    _require(metric)
    if quality not in _VALID_QUALITY:
        raise SchemaError(f"invalid quality {quality!r}")
    if source is not None and source not in _VALID_SOURCE:
        raise SchemaError(f"invalid source {source!r}")
    if medium is not None and medium not in _VALID_MEDIUM:
        raise SchemaError(f"invalid medium {medium!r}")

    env: dict[str, Any] = {
        "t": t_ms if t_ms is not None else int(time.time() * 1000),
        "v": value,
    }
    if include_unit:
        env["u"] = canonical_unit(metric)
    if quality != "good":
        env["q"] = quality
    if source is not None:
        env["src"] = source
    if medium is not None:
        env["medium"] = medium
    if seq is not None:
        env["seq"] = seq
    if cid is not None:
        env["cid"] = cid
    return env


# ── Command plane (v1.1) ──────────────────────────────────────────────────────
# A command is either a bare scalar (the v1.0 form a dashboard toggle still sends) or an
# envelope carrying correlation, ownership and expiry. Both are accepted on the wire;
# `parse_command` normalises them so a receiver never has to branch on the form.

ACK_ERRORS = frozenset({
    "min_off_time", "min_on_time", "max_cycles", "outranked",
    "not_writable", "out_of_range", "safe_mode", "unreachable", "device_error",
    # v1.4, pairing a Matter device by its code (hub.pair_code): no such device answered,
    # it refused the code, the code is not a Matter pairing code, or the hub does not trust
    # the device's certificate (a test certificate on a hub not set to accept them)
    "not_found", "wrong_code", "invalid_code", "untrusted",
    # engine-start conditions: an operator needs these distinguishable, because the fix
    # for each is different — wait, open a breaker, or go and buy diesel.
    "interlock", "no_fuel",
})


_NON_NUMERIC_UNITS = frozenset({"enum", "bool", "rgb-hex"})


def _check_commanded_value(metric: str, value: Any) -> None:
    """Reject a value the metric cannot hold, before it reaches a contactor."""
    allowed = enum_values(metric)
    if allowed is not None and value not in allowed:
        raise SchemaError(f"{metric} accepts {allowed}, got {value!r}")
    unit = canonical_unit(metric)
    if unit == "bool" and not isinstance(value, bool):
        raise SchemaError(f"{metric} is a boolean point, got {value!r}")
    # A numeric point must be given a number. Without this a stray "" or "on" reaches the
    # transport as a string and fails there — in an MQTT callback, where the traceback is
    # a dead client loop rather than a refused command.
    if unit not in _NON_NUMERIC_UNITS and allowed is None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SchemaError(f"{metric} is numeric ({unit}), got {value!r}")
    rng = value_range(metric)
    if rng is not None and isinstance(value, (int, float)) and not isinstance(value, bool):
        if not rng[0] <= value <= rng[1]:
            raise SchemaError(f"{metric} out of range {rng}: {value}")


def build_command(
    metric: str,
    value: Any,
    *,
    cmd_id: str | None = None,
    by: str | None = None,
    priority: int | None = None,
    ttl: int | None = None,
    expires_at_ms: int | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Build a command envelope for a writable point (command.envelope.schema.json)."""
    _require(metric)
    if not is_writable(metric):
        raise SchemaError(f"metric {metric!r} is not writable in the registry")
    _check_commanded_value(metric, value)
    if priority is not None and not 0 <= priority <= 100:
        raise SchemaError(f"priority must be 0-100, got {priority}")
    if ttl is not None and ttl < 0:
        raise SchemaError(f"ttl must not be negative, got {ttl}")

    cmd: dict[str, Any] = {"v": value}
    for key, val in (("id", cmd_id), ("by", by), ("prio", priority),
                     ("ttl", ttl), ("exp", expires_at_ms), ("reason", reason)):
        if val is not None:
            cmd[key] = val
    return cmd


def parse_command(payload: Any) -> tuple[Any, dict[str, Any]]:
    """Normalise either command form to (value, metadata).

    A bare scalar yields empty metadata, so a receiver written against the envelope
    keeps working with a v1.0 publisher — that back-compatibility is the point.
    """
    if isinstance(payload, dict):
        if "v" not in payload:
            raise SchemaError("command envelope has no 'v'")
        return payload["v"], {k: val for k, val in payload.items() if k != "v"}
    return payload, {}


def build_ack(
    cmd_id: str,
    ok: bool,
    *,
    t_ms: int | None = None,
    state: Any = None,
    err: str | None = None,
    retry_after: int | None = None,
) -> dict[str, Any]:
    """Build the /ack payload confirming or refusing a command."""
    if not ok and err is None:
        raise SchemaError("a refused command must carry an err code")
    if err is not None and err not in ACK_ERRORS:
        raise SchemaError(f"unknown ack error {err!r} (expected one of {sorted(ACK_ERRORS)})")

    ack: dict[str, Any] = {
        "id": cmd_id,
        "ok": ok,
        "t": t_ms if t_ms is not None else int(time.time() * 1000),
    }
    if state is not None:
        ack["state"] = state
    if err is not None:
        ack["err"] = err
    if retry_after is not None:
        ack["retry_after"] = retry_after
    return ack
