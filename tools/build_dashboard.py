"""Compile + VALIDATE a dashboard authoring spec (YAML) → runtime dashboard.json,
with optional per-client theming and a themed PWA manifest.

    python tools/build_dashboard.py dashboard/site.example.yaml
    python tools/build_dashboard.py site.yaml --theme dashboard/themes/client.yaml --out-dir build/

Author-time validation (against the FROZEN v1.0 registry — errors fail the build):
  - every card type is known; bind/write topics have the canonical shape
    ms/<site>/<device>/<channel>/<metric>[/cmd] and match the spec's site
  - every metric exists in metrics.yaml; write targets must be writable metrics
  - chart cards name a registry metric and an explicit device
  - pair cards ("Add a device", docs/radios.md §3) name only their `hub`; the build fills in
    the hub.permit_join reading and write topics and the $meta watch that lists what joined
  - camera cards name a go2rtc stream, and the spec names the `video` endpoint serving it

A theme file scopes branding per client: {name, brand, logo, mode} — merged into
spec.theme (+ title), and stamped into the emitted manifest.webmanifest.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

# Load the canonical schema module DIRECTLY rather than via `from iotcore import schema`:
# building a dashboard is a build-time concern and must not drag in an MQTT client
# (iotcore/__init__ imports the adapter, which needs paho). schema.py needs only PyYAML.
_spec = importlib.util.spec_from_file_location(
    "iotcore_schema", ROOT / "sdk" / "iotcore" / "schema.py")
schema = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(schema)

CARD_TYPES = {"metric", "gauge", "source-split", "switch", "chart", "pair", "camera"}

# Keys app.js actually reads off a card, plus the page-level keys. An unrecognised key is
# almost always a typo or, more insidiously, an unquoted comma in a YAML flow mapping:
#   { title: Site load, last 24 h, metric: ... }
# parses as title "Site load" plus a stray key "last 24 h", and without this check the
# build happily emits a card with a truncated title.
CARD_KEYS = {
    "type", "title", "bind", "write", "writeRoles", "roles", "format", "unit",
    "history", "alert", "min", "max", "warn", "channel",
    "metric", "device", "bucket", "hours", "refresh", "stream",
    "hub", "seconds", "watch",                     # pair card
    "matter", "code", "zigbee",                    # pair card: a Matter controller on the hub
}
PAGE_KEYS = {"name", "cards", "roles"}


def check_topic(topic: str, site: str, *, cmd: bool = False) -> str | None:
    parts = topic.split("/")
    if len(parts) != (6 if cmd else 5) or parts[0] != "ms":
        return f"bad topic shape {topic!r}"
    if parts[1] != site:
        return f"topic site {parts[1]!r} != spec site {site!r}"
    if not schema.is_metric(parts[4]):
        return f"unknown metric {parts[4]!r}"
    if cmd:
        if parts[5] != "cmd":
            return f"write topic must end in /cmd: {topic!r}"
        if not schema.is_writable(parts[4]):
            return f"metric {parts[4]!r} is not writable in the registry"
    return None


def expand(spec: dict) -> None:
    """Fill in what a card's short form implies (a pair card's topics, from its hub)."""
    site = spec.get("site")
    for page in spec.get("pages", []):
        for card in page.get("cards", []):
            if card.get("type") == "pair" and card.get("hub") and site:
                base = f"ms/{site}/{card['hub']}/main/hub.permit_join"
                card.setdefault("bind", base)
                card.setdefault("write", base + "/cmd")
                card.setdefault("watch", f"ms/{site}/+/$meta")
                card.setdefault("seconds", 120)
                if card.get("matter"):
                    card.setdefault("code", f"ms/{site}/{card['hub']}/main/hub.pair_code")


def validate(spec: dict) -> list[str]:
    errors: list[str] = []
    site = spec.get("site")
    if not site:
        errors.append("spec is missing `site`")
    for page in spec.get("pages", []):
        unknown_page = sorted(set(page) - PAGE_KEYS)
        if unknown_page:
            errors.append(f"page {page.get('name', '?')!r}: unknown key(s) "
                          f"{', '.join(repr(k) for k in unknown_page)}")
        for card in page.get("cards", []):
            where = f"{page.get('name', '?')} / {card.get('title', '?')}"
            unknown = sorted(set(card) - CARD_KEYS)
            if unknown:
                errors.append(
                    f"{where}: unknown key(s) {', '.join(repr(k) for k in unknown)}"
                    " — check for an unquoted comma in a YAML flow mapping")
            ctype = card.get("type")
            if ctype not in CARD_TYPES:
                errors.append(f"{where}: unknown card type {ctype!r}")
                continue
            if ctype == "camera":
                stream = card.get("stream")
                if not isinstance(stream, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", stream):
                    errors.append(f"{where}: camera cards need a go2rtc `stream` name, got {stream!r}")
                if not spec.get("video"):
                    errors.append(f"{where}: camera cards need the spec's `video` endpoint")
                if card.get("bind") or card.get("write"):
                    errors.append(f"{where}: camera cards take `device`, not bind/write")
                continue
            if ctype == "chart":
                metric = card.get("metric")
                if not metric or not schema.is_metric(metric):
                    errors.append(f"{where}: unknown metric {metric!r}")
                if not card.get("device"):
                    errors.append(f"{where}: chart cards need an explicit `device`")
                continue
            if ctype == "pair":
                if not card.get("hub"):
                    errors.append(f"{where}: pair cards name the `hub` they open joining on")
                    continue
                if not 1 <= int(card.get("seconds", 120)) <= 254:
                    errors.append(f"{where}: seconds must be 1-254 (Zigbee's limit)")
                if card.get("code") and site:
                    err = check_topic(card["code"] + "/cmd", site, cmd=True)
                    if err:
                        errors.append(f"{where}: code: {err}")
                if card.get("zigbee") is False and not card.get("code"):
                    errors.append(f"{where}: a pair card with zigbee: false needs matter: true")
            bind = card.get("bind")
            if not bind:
                errors.append(f"{where}: missing `bind`")
            elif site:
                err = check_topic(bind, site)
                if err:
                    errors.append(f"{where}: {err}")
            if card.get("write") and site:
                err = check_topic(card["write"], site, cmd=True)
                if err:
                    errors.append(f"{where}: {err}")
    return errors


def apply_theme(spec: dict, theme: dict) -> None:
    spec.setdefault("theme", {}).update(
        {k: v for k, v in theme.items() if k in ("brand", "logo", "mode", "accent")})
    if theme.get("name"):
        spec["title"] = theme["name"]


def build_manifest(spec: dict, out_dir: Path) -> None:
    manifest = json.loads((ROOT / "dashboard" / "manifest.webmanifest").read_text())
    manifest["name"] = spec.get("title", manifest["name"])
    manifest["short_name"] = spec.get("title", manifest["short_name"])[:24]
    brand = (spec.get("theme") or {}).get("brand")
    if brand:
        manifest["theme_color"] = brand
    (out_dir / "manifest.webmanifest").write_text(json.dumps(manifest, indent=2))


def build(src: Path, theme_path: Path | None, out_dir: Path) -> Path:
    spec = yaml.safe_load(src.read_text())
    if theme_path is not None:
        apply_theme(spec, yaml.safe_load(theme_path.read_text()))
    expand(spec)
    errors = validate(spec)
    if errors:
        raise SystemExit("dashboard spec INVALID:\n  - " + "\n  - ".join(errors))
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "dashboard.json"
    out.write_text(json.dumps(spec, indent=2) + "\n")
    build_manifest(spec, out_dir)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Validate + compile a dashboard spec")
    ap.add_argument("src", type=Path, help="authoring spec (YAML)")
    ap.add_argument("--theme", type=Path, help="per-client theme YAML")
    ap.add_argument("--out-dir", type=Path, default=ROOT / "dashboard")
    args = ap.parse_args()
    out = build(args.src, args.theme, args.out_dir)
    print(f"wrote {out} (+ manifest.webmanifest)")


if __name__ == "__main__":
    main()
