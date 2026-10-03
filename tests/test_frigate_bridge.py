"""Integration: fake Frigate -> bridge -> canonical topics — object counts (summed per metric,
per zone channel), motion, recording state, and camera liveness from stats/availability."""
import json
import threading
import time
import uuid

import jsonschema
import paho.mqtt.client as mqtt
import pytest

from adapters.frigate_bridge import FrigateBridge
from conftest import ROOT, wait_for

SITE = "t-frigate"


@pytest.fixture
def rig(broker, observer, tmp_path):
    base = f"frigatetest_{uuid.uuid4().hex[:6]}"
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(f"""
site: {SITE}
frigate_base: {base}
cameras:
  gate-cam:
    name: gate
    model: reolink.rlc-510a
    zones: {{ driveway: driveway }}
  shop-cam: {{ name: shop, model: tapo.c210 }}
""")
    bridge = FrigateBridge(cfg)
    threading.Thread(target=bridge.run, daemon=True).start()

    fake = mqtt.Client(client_id=f"fake-frigate-{uuid.uuid4().hex[:6]}")
    fake.connect("localhost", 1883)
    fake.loop_start()

    obs = observer(f"ms/{SITE}/#")
    time.sleep(0.5)
    yield obs, fake, base
    fake.loop_stop()
    fake.disconnect()
    bridge._client.disconnect()


def env(obs, dev, metric, channel="main"):
    return obs.env(f"ms/{SITE}/{dev}/{channel}/{metric}")


def test_person_count_is_occupancy_and_vehicles_sum(rig):
    obs, fake, base = rig
    fake.publish(f"{base}/gate/person", "2", qos=1)
    fake.publish(f"{base}/gate/car", "1", qos=1)
    fake.publish(f"{base}/gate/motorcycle", "2", qos=1)
    assert wait_for(lambda: (env(obs, "gate-cam", "security.vehicles") or {}).get("v") == 3)
    assert env(obs, "gate-cam", "environment.occupancy")["v"] == 2
    # one label leaving view lowers the sum, not resets it
    fake.publish(f"{base}/gate/car", "0", qos=1)
    assert wait_for(lambda: env(obs, "gate-cam", "security.vehicles")["v"] == 2)


def test_zone_counts_land_on_the_zone_channel(rig):
    obs, fake, base = rig
    fake.publish(f"{base}/driveway/car", "1", qos=1)
    assert wait_for(lambda: env(obs, "gate-cam", "security.vehicles", "driveway"))
    assert env(obs, "gate-cam", "security.vehicles", "driveway")["v"] == 1
    assert env(obs, "gate-cam", "security.vehicles") is None   # main untouched


def test_ignored_topics_publish_nothing(rig):
    obs, fake, base = rig
    fake.publish(f"{base}/gate/dog", "1", qos=1)          # unmapped label
    fake.publish(f"{base}/gate/all", "5", qos=1)          # Frigate's own total
    fake.publish(f"{base}/gate/person/snapshot", b"\xff\xd8jpeg", qos=1)
    fake.publish(f"{base}/gate/motion", "ON", qos=1)      # sentinel: last one processed
    assert wait_for(lambda: env(obs, "gate-cam", "security.motion"))
    readings = [t for t in obs.seen if t.startswith(f"ms/{SITE}/gate-cam/main/")]
    assert readings == [f"ms/{SITE}/gate-cam/main/security.motion"]


def test_motion_and_recording_are_bools(rig):
    obs, fake, base = rig
    fake.publish(f"{base}/shop/motion", "ON", qos=1)
    fake.publish(f"{base}/shop/recordings/state", "OFF", qos=1)
    assert wait_for(lambda: env(obs, "shop-cam", "security.recording"))
    assert env(obs, "shop-cam", "security.motion")["v"] is True
    assert env(obs, "shop-cam", "security.recording")["v"] is False
    assert env(obs, "shop-cam", "security.motion")["u"] == "bool"


def test_online_from_stats_and_availability(rig):
    obs, fake, base = rig
    stats = {"cameras": {"gate": {"camera_fps": 5.1}, "shop": {"camera_fps": 0.0}}}
    fake.publish(f"{base}/stats", json.dumps(stats), qos=1)
    assert wait_for(lambda: obs.seen.get(f"ms/{SITE}/gate-cam/$online") == "true")
    assert wait_for(lambda: obs.seen.get(f"ms/{SITE}/shop-cam/$online") == "false")
    fake.publish(f"{base}/available", "stopped", qos=1)
    assert wait_for(lambda: obs.seen.get(f"ms/{SITE}/gate-cam/$online") == "false")


def test_online_from_per_role_status(rig):
    """Frigate 0.18+: frigate/<camera>/status/<role>. Any live role keeps the camera online."""
    obs, fake, base = rig
    fake.publish(f"{base}/shop/status/detect", "online", qos=1)
    fake.publish(f"{base}/shop/status/record", "offline", qos=1)
    assert wait_for(lambda: obs.seen.get(f"ms/{SITE}/shop-cam/$online") == "true")
    fake.publish(f"{base}/shop/status/detect", "disabled", qos=1)
    assert wait_for(lambda: obs.seen.get(f"ms/{SITE}/shop-cam/$online") == "false")


def test_descriptor_lists_zone_channels(rig):
    obs, _, _ = rig
    assert wait_for(lambda: f"ms/{SITE}/gate-cam/$meta" in obs.seen)
    meta = json.loads(obs.seen[f"ms/{SITE}/gate-cam/$meta"])
    jsonschema.validate(meta, json.loads(
        (ROOT / "schema" / "canonical" / "device-descriptor.schema.json").read_text()))
    assert meta["adapter"] == "frigate_bridge@0.1"
    channels = {ch["id"]: ch for ch in meta["channels"]}
    assert set(channels) == {"main", "driveway"}
    assert "security.motion" in channels["main"]["points"]
    assert channels["driveway"]["label"] == "driveway"
    assert "environment.occupancy" in channels["driveway"]["points"]
