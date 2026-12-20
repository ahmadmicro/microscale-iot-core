"""Author-time dashboard validation: the build fails on specs that violate the frozen
contract, and theming produces a branded spec + manifest."""
import json
import sys

import pytest
import yaml

from conftest import ROOT

sys.path.insert(0, str(ROOT / "tools"))
from build_dashboard import CARD_KEYS, build, validate  # noqa: E402

GOOD = ROOT / "dashboard" / "site.example.yaml"


def _spec(**overrides):
    spec = yaml.safe_load(GOOD.read_text())
    spec.update(overrides)
    return spec


def test_example_spec_is_valid_and_builds(tmp_path):
    out = build(GOOD, None, tmp_path)
    spec = json.loads(out.read_text())
    assert spec["site"] == "acme-lagos"
    assert (tmp_path / "manifest.webmanifest").exists()


def test_theme_brands_spec_and_manifest(tmp_path):
    out = build(GOOD, ROOT / "dashboard" / "themes" / "example-client.yaml", tmp_path)
    spec = json.loads(out.read_text())
    assert spec["title"] == "SchimaticBlue Energy"
    assert spec["theme"]["brand"] == "#1d4ed8"
    manifest = json.loads((tmp_path / "manifest.webmanifest").read_text())
    assert manifest["theme_color"] == "#1d4ed8"
    assert manifest["name"] == "SchimaticBlue Energy"


def _first_card(spec):
    return spec["pages"][0]["cards"][0]


def test_unknown_metric_fails():
    spec = _spec()
    _first_card(spec)["bind"] = "ms/acme-lagos/x/main/electrical.wattage"
    assert any("electrical.wattage" in e for e in validate(spec))


def test_wrong_site_fails():
    spec = _spec(site="other-site")
    assert any("!= spec site" in e for e in validate(spec))


def test_write_to_non_writable_metric_fails():
    spec = _spec()
    card = _first_card(spec)
    card["write"] = "ms/acme-lagos/x/main/electrical.voltage/cmd"
    assert any("not writable" in e for e in validate(spec))


def test_chart_needs_registry_metric_and_device():
    spec = _spec()
    chart = spec["pages"][1]["cards"][0]
    chart["metric"] = "electrical.nope"
    del chart["device"]
    errors = validate(spec)
    assert any("electrical.nope" in e for e in errors)
    assert any("explicit `device`" in e for e in errors)


def test_unknown_card_type_fails():
    spec = _spec()
    _first_card(spec)["type"] = "dial"
    assert any("unknown card type" in e for e in validate(spec))


def test_runtime_json_is_built_from_example():
    """dashboard.json must stay the compiled artifact of the authoring spec."""
    built = yaml.safe_load(GOOD.read_text())
    current = json.loads((ROOT / "dashboard" / "dashboard.json").read_text())
    assert current == built


# ---- "Add a device" (pair card, docs/radios.md §3) ----

def _pair_spec(card):
    return {"site": "forge-a1", "title": "Home", "broker": "wss://x/mqtt",
            "pages": [{"name": "Devices", "cards": [card]}]}


def test_a_pair_card_names_its_hub_and_the_build_fills_in_the_topics(tmp_path):
    src = tmp_path / "s.yaml"
    src.write_text(yaml.safe_dump(_pair_spec({"type": "pair", "title": "Add a device", "hub": "hub-01"})))
    card = json.loads(build(src, None, tmp_path).read_text())["pages"][0]["cards"][0]
    assert card["bind"] == "ms/forge-a1/hub-01/main/hub.permit_join"
    assert card["write"] == "ms/forge-a1/hub-01/main/hub.permit_join/cmd"
    assert card["watch"] == "ms/forge-a1/+/$meta"
    assert card["seconds"] == 120


def test_a_pair_card_without_a_hub_or_with_too_long_a_window_is_refused():
    assert any("hub" in e for e in validate(_pair_spec({"type": "pair", "title": "Add"})))
    from build_dashboard import expand
    spec = _pair_spec({"type": "pair", "title": "Add", "hub": "hub-01", "seconds": 600})
    expand(spec)
    assert any("1-254" in e for e in validate(spec))


def test_a_pair_card_on_a_matter_hub_gets_the_pairing_code_topic(tmp_path):
    src = tmp_path / "s.yaml"
    src.write_text(yaml.safe_dump(_pair_spec({"type": "pair", "title": "Add a device", "hub": "hub-01",
                                              "matter": True})))
    card = json.loads(build(src, None, tmp_path).read_text())["pages"][0]["cards"][0]
    assert card["code"] == "ms/forge-a1/hub-01/main/hub.pair_code"
    assert card["bind"] == "ms/forge-a1/hub-01/main/hub.permit_join"      # Zigbee joining stays
    # a Matter-only hub hides the Zigbee button, and must have the code box
    from build_dashboard import expand
    spec = _pair_spec({"type": "pair", "title": "Add", "hub": "hub-01", "zigbee": False})
    expand(spec)
    assert any("matter: true" in e for e in validate(spec))


def test_unknown_card_key_fails():
    """An unquoted comma in a YAML flow mapping silently splits a value into a stray key:
    `{ title: Site load, last 24 h, metric: ... }` yields title "Site load" plus the key
    "last 24 h". The build must refuse it rather than emit a truncated title."""
    spec = _spec()
    card = _first_card(spec)
    card["last 24 h"] = None
    errors = validate(spec)
    assert any("unknown key" in e and "last 24 h" in e for e in errors)


def test_misspelled_card_key_fails():
    spec = _spec()
    _first_card(spec)["formatt"] = "power"
    assert any("formatt" in e for e in validate(spec))


def test_unknown_page_key_fails():
    spec = _spec()
    spec["pages"][0]["carsd"] = []
    assert any("unknown key" in e and "carsd" in e for e in validate(spec))


def test_every_key_the_app_reads_is_accepted():
    """CARD_KEYS must stay a superset of what app.js reads off a card, or a valid spec
    starts failing the build. Read the property names out of app.js rather than trusting
    this list to be maintained by hand."""
    import re
    app = (ROOT / "dashboard" / "app.js").read_text()
    used = set(re.findall(r"\bdef\.([a-zA-Z_]+)", app))
    assert used <= CARD_KEYS, f"app.js reads card keys the build would reject: {used - CARD_KEYS}"


def _camera_spec(card, **overrides):
    spec = _spec(**overrides)
    spec["pages"] = [{"name": "Cameras", "cards": [card]}]
    return spec


def test_camera_card_validates():
    assert validate(_camera_spec(
        {"type": "camera", "title": "Gate", "stream": "front_gate_sub", "device": "front-gate"})) == []


def test_camera_card_needs_a_stream_and_a_video_endpoint():
    errors = validate(_camera_spec({"type": "camera", "title": "Gate"}, video=None))
    assert any("stream" in e for e in errors)
    assert any("video" in e for e in errors)


def test_camera_stream_name_cannot_smuggle_a_query():
    """The stream name ends up in the signalling URL. app.js encodes it, but a name that
    is not a bare go2rtc identifier is a typo or worse — refuse it at build time."""
    errors = validate(_camera_spec(
        {"type": "camera", "title": "Gate", "stream": "gate&src=other_site_cam"}))
    assert any("stream" in e for e in errors)
