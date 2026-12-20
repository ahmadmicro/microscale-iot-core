"""The hub's cloud link (hub/cloud_link.py, docs/hub.md) and the bench check for radios step 1b:
cut the internet and the hub keeps working; readings replay on reconnect; nothing is applied
twice.

Two real brokers (the hub's own and a stand-in for the cloud, both mosquitto on free ports, so
the test can kill the cloud one), the REAL provisioning API on a throwaway Postgres (as in
test_device_keys.py), and a stand-in bridge that logs in to the link's local API exactly as the
Zigbee, Matter and LoRa bridges do. Skips without mosquitto or Postgres binaries.
"""
import json
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import paho.mqtt.client as mqtt
import pytest

from conftest import ROOT, wait_for
from test_device_keys import AUTH, client, dsn  # noqa: F401 — fixtures: the API on Postgres

sys.path.insert(0, str(ROOT))

from hub.cloud_link import CloudLink, Spool  # noqa: E402
from iotcore.hub import HubSession, urllib_http  # noqa: E402
from iotcore import hub as sdk_hub  # noqa: E402

API = "http://api.test"
MOSQUITTO = shutil.which("mosquitto") or next(
    (p for p in ("/opt/homebrew/opt/mosquitto/sbin/mosquitto", "/usr/sbin/mosquitto") if Path(p).exists()), None)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Mosquitto:
    def __init__(self, tmp: Path, port: int, extra: str = "allow_anonymous true\n"):
        self.port, self.conf = port, tmp / f"mosq-{port}.conf"
        self.conf.write_text(f"listener {port} 127.0.0.1\n{extra}")
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen([MOSQUITTO, "-c", str(self.conf)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert wait_for(self._up, 5), "mosquitto did not start"
        return self

    def _up(self) -> bool:
        try:
            socket.create_connection(("127.0.0.1", self.port), 0.2).close()
            return True
        except OSError:
            return False

    def stop(self):
        if self.proc:
            self.proc.kill()
            self.proc.wait()
            self.proc = None


class Collector:
    """Every message on a broker, in order (live and retained)."""

    def __init__(self, port: int, *filters: str):
        self.msgs: list[tuple[str, str, bool]] = []
        self.c = mqtt.Client(client_id=f"col-{uuid.uuid4().hex[:6]}")
        self.c.on_message = lambda c, u, m: self.msgs.append(
            (m.topic, m.payload.decode(errors="replace"), bool(m.retain)))
        self.c.on_connect = lambda c, u, f, rc: [c.subscribe(x, qos=1) for x in filters]
        self.c.connect("127.0.0.1", port)
        self.c.loop_start()

    def on(self, topic: str) -> list[str]:
        return [p for t, p, _ in self.msgs if t == topic]

    def close(self):
        self.c.loop_stop()
        self.c.disconnect()


needs_mosquitto = pytest.mark.skipif(not MOSQUITTO, reason="no mosquitto binary")


def test_child_ids_match_the_api():
    from historian import provision
    assert sdk_hub.RADIOS == provision.RADIOS
    assert sdk_hub.ID_RE.pattern == provision.ID_RE.pattern
    for radio, addr in [("zigbee", "0x00158d0004a1b2c3"), ("thread", "EVE-ENERGY-0001-ab12cd"),
                        ("lora", "70b3d57ed0012345"), ("matter", "0xFFF1:8000:SN-12345678")]:
        assert sdk_hub.child_id(radio, addr) == provision.child_id(radio, addr)


def test_spool_keeps_order_and_bounds(tmp_path):
    sp = Spool(tmp_path / "s.sqlite", max_rows=3)
    for i in range(5):
        sp.add(f"t/{i}", str(i), "d")
    assert len(sp) == 3 and sp.dropped == 2
    rows = sp.batch(10)
    assert [r[2] for r in rows] == ["2", "3", "4"]           # the oldest went first
    sp.remove([rows[0][0]])
    sp2 = Spool(tmp_path / "s.sqlite", max_rows=3)           # a power cut: it is all still there
    assert [r[2] for r in sp2.batch(10)] == ["3", "4"]


@pytest.fixture
def rig(client, tmp_path):  # noqa: F811
    if not MOSQUITTO:
        pytest.skip("no mosquitto binary")
    local = Mosquitto(tmp_path, _free_port()).start()
    cloud = Mosquitto(tmp_path, _free_port()).start()
    site = f"forge-{uuid.uuid4().hex[:6]}"
    r = client.post("/keys", json={"site": site, "device": "hub-01", "role": "hub"}, headers=AUTH)
    assert r.status_code == 201, r.text
    online = threading.Event()
    online.set()

    def http(method, url, body, headers):
        if not online.is_set():
            raise OSError("network is unreachable")
        r = client.request(method, url[len(API):], json=body, headers=headers)
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, None

    api_port = _free_port()
    (tmp_path / "local.key").write_text("local-key-123")
    cfg = {
        "hub": {"api": API, "key": r.json()["key"]},
        "cloud_broker": {"url": f"mqtt://127.0.0.1:{cloud.port}"},
        "local_broker": {"url": f"mqtt://127.0.0.1:{local.port}", "username": "hub", "password": "local-pw"},
        "local_api": {"listen": f"127.0.0.1:{api_port}", "key_file": str(tmp_path / "local.key")},
        "state_dir": str(tmp_path / "state"),
        "radios": ["zigbee", "lora"],
        "dashboard": {"out": str(tmp_path / "site" / "dashboard.json"), "broker": "/mqtt"},
    }
    links: list[CloudLink] = []

    def start_link() -> CloudLink:
        link = CloudLink(cfg, http=http)
        links.append(link)
        threading.Thread(target=link.run, kwargs={"every": 0.2}, daemon=True).start()
        return link

    yield {"site": site, "local": local, "cloud": cloud, "online": online, "start": start_link,
           "local_api": f"http://127.0.0.1:{api_port}", "client": client, "tmp": tmp_path}
    for link in links:
        link.stop()
    local.stop()
    cloud.stop()


class Bridge:
    """Stands in for a radio bridge: logs in to the hub's local API, registers its devices, keeps
    what commands reach it, and publishes readings on the hub's broker."""

    def __init__(self, rig):
        self.rig = rig
        self.hub = HubSession(rig["local_api"], "local-key-123", http=urllib_http)
        self.hub.login()
        self.cmds: list[tuple[str, dict]] = []
        self.c = mqtt.Client(client_id=f"bridge-{uuid.uuid4().hex[:6]}")
        self.c.username_pw_set(self.hub.username, self.hub.token)
        self.c.on_message = lambda c, u, m: self.cmds.append((m.topic, json.loads(m.payload)))
        self.c.on_connect = lambda c, u, f, rc: c.subscribe(f"ms/{self.hub.site}/+/+/+/cmd", qos=1)
        self.c.connect("127.0.0.1", rig["local"].port)
        self.c.loop_start()
        self.seq = 0

    def reading(self, device: str, metric: str, value, **kw):
        self.seq += 1
        env = {"t": int(time.time() * 1000), "v": value, "seq": self.seq, **kw}
        self.c.publish(f"ms/{self.hub.site}/{device}/main/{metric}", json.dumps(env), qos=1, retain=True)

    def close(self):
        self.c.loop_stop()
        self.c.disconnect()


def _children(rig) -> set[str]:
    r = rig["client"].get(f"/hubs/{rig['site']}/hub-01/children", headers=AUTH)
    return {c["child"] for c in r.json()} if r.status_code == 200 else set()


def test_internet_cut_bench_check(rig):
    site = rig["site"]
    link = rig["start"]()
    assert wait_for(lambda: link.site == site and link.cloud_up, 10), "the link never reached the cloud"

    up = Collector(rig["cloud"].port, f"ms/{site}/#")
    bridge = Bridge(rig)
    assert (bridge.hub.site, bridge.hub.hub) == (site, "hub-01")          # learnt through the hub
    plug = bridge.hub.register("zigbee", "0x00158d0004a1b2c3", model="aqara.sp-euc01", name="Pump")
    assert plug == "zb-a1b2c3"
    assert wait_for(lambda: plug in _children(rig), 10), "the child never reached the cloud"
    assert wait_for(lambda: plug in link._cloud_children, 10)

    # online: a reading goes up, the hub announces itself, a cloud command comes down once
    bridge.reading(plug, "device.relay", False)
    t_relay = f"ms/{site}/{plug}/main/device.relay"
    assert wait_for(lambda: up.on(t_relay), 5)
    meta = json.loads(up.on(f"ms/{site}/hub-01/$meta")[-1])
    assert meta["model"] == "microscale.hub" and meta["channels"][0]["points"] == ["hub.children", "hub.permit_join"]
    assert up.on(f"ms/{site}/hub-01/$online")[-1] == "true"

    sender = mqtt.Client(client_id="dash")
    sender.connect("127.0.0.1", rig["cloud"].port)
    sender.loop_start()
    t_cmd = f"ms/{site}/{plug}/main/device.relay/cmd"
    sender.publish(t_cmd, json.dumps({"v": True, "id": "c1", "by": "alice"}), qos=1)
    assert wait_for(lambda: len(bridge.cmds) == 1, 5)
    sender.publish(t_cmd, json.dumps({"v": True, "id": "c1", "by": "alice"}), qos=1)     # redelivered
    sender.publish(t_cmd, json.dumps({"v": False, "id": "c2", "exp": 1000}), qos=1)      # long expired
    sender.publish(t_cmd, json.dumps({"v": False, "id": "c3"}), qos=1)
    assert wait_for(lambda: len(bridge.cmds) == 2, 5)
    time.sleep(0.5)
    assert [c["id"] for _, c in bridge.cmds] == ["c1", "c3"]              # once each, never stale

    # a command made on the hub (LAN dashboard, HEM, scheduler) stays on the hub
    bridge.c.publish(f"ms/{site}/{plug}/main/device.relay/cmd", json.dumps({"v": True, "id": "lan-1"}), qos=1)
    assert wait_for(lambda: any(c.get("id") == "lan-1" for _, c in bridge.cmds), 5)
    bridge.c.publish(f"ms/{site}/{plug}/main/device.relay/ack", json.dumps({"ok": True, "cid": "lan-1"}), qos=1)
    assert wait_for(lambda: up.on(f"ms/{site}/{plug}/main/device.relay/ack"), 5)
    assert not [t for t, p, _ in up.msgs if t.endswith("/cmd") and "lan-1" in p]

    # ── the internet goes ──
    rig["online"].clear()
    rig["cloud"].stop()
    up.close()
    assert wait_for(lambda: not link.cloud_up, 10)
    n_cmds = len(bridge.cmds)

    for v in (22.0, 23.0, 24.0):
        bridge.reading(plug, "environment.temperature", v)
    # local switching keeps working
    bridge.c.publish(t_cmd, json.dumps({"v": False, "id": "lan-2", "by": "schedule"}), qos=1)
    assert wait_for(lambda: len(bridge.cmds) == n_cmds + 1, 5)
    # a device paired with the internet down is a child at once, by the cloud's own rule
    node = bridge.hub.register("lora", "70b3d57ed0012345", model="forge-weather")
    assert node == "lora-012345"
    for v in (61.0, 62.0):
        bridge.reading(node, "environment.humidity", v)
    assert wait_for(lambda: len(link.spool) == 5, 5), len(link.spool)
    assert node not in _children(rig)

    # the hub restarts while still offline: the spool and the children are on disk
    link.stop()
    link = rig["start"]()
    time.sleep(1.0)
    assert len(link.spool) == 5 and node in link.children
    bridge2 = Bridge(rig)                                                  # a bridge restarting offline
    assert bridge2.hub.covers(node)
    bridge2.close()

    # ── the internet comes back ──
    rig["cloud"].start()
    back = Collector(rig["cloud"].port, f"ms/{site}/#")
    rig["online"].set()
    assert wait_for(lambda: node in _children(rig), 15), "the offline child never reached the cloud"
    t_temp = f"ms/{site}/{plug}/main/environment.temperature"
    t_hum = f"ms/{site}/{node}/main/environment.humidity"
    assert wait_for(lambda: len(link.spool) == 0, 15), f"spool not drained: {len(link.spool)}"
    assert wait_for(lambda: len(back.on(t_hum)) >= 2, 10)

    temps = [json.loads(p) for p in back.on(t_temp)]
    stale = [e for e in temps if e.get("q") == "stale"]
    assert [e["v"] for e in stale] == [22.0, 23.0, 24.0]                   # oldest first, marked
    assert temps[-1]["v"] == 24.0                                          # and the latest is current
    hums = [json.loads(p) for p in back.on(t_hum)]
    assert [e["v"] for e in hums if e.get("q") == "stale"] == [61.0, 62.0]
    # nothing was applied twice: no command came down again on reconnect
    assert [c["id"] for _, c in bridge.cmds].count("c1") == 1
    assert link.health()["pending"] == [] and link.health()["cloud"] is True
    back.close()
    sender.loop_stop()
    bridge.close()


def test_removed_and_refused_children(rig):
    site = rig["site"]
    link = rig["start"]()
    assert wait_for(lambda: link.cloud_up, 10)
    bridge = Bridge(rig)
    dev = bridge.hub.register("zigbee", "0x0000000000aabbcc")
    assert wait_for(lambda: dev in _children(rig), 10)

    # removed on the hub -> removed in the cloud
    status, _ = urllib_http("DELETE", f"{rig['local_api']}/hub/children/{dev}", None,
                            {"Authorization": f"Bearer {bridge.hub.token}"})
    assert status == 200
    assert wait_for(lambda: dev not in _children(rig), 10)

    # a child the cloud refuses (it holds a key of its own) is refused on the hub too
    r = rig["client"].post("/keys", json={"site": site, "device": "zb-ddeeff"}, headers=AUTH)
    assert r.status_code == 201
    assert bridge.hub.register("zigbee", "0x0000000000ddeeff") == "zb-ddeeff"   # the hub cannot know yet
    assert wait_for(lambda: link.children.get("zb-ddeeff", {}).get("refused"), 10)
    status, reply = urllib_http("POST", f"{rig['local_api']}/hub/children",
                                {"radio": "zigbee", "address": "0x0000000000ddeeff"},
                                {"Authorization": f"Bearer {bridge.hub.token}"})
    assert status == 409 and "key of its own" in reply["detail"]

    # wrong local credentials are refused
    assert urllib_http("POST", f"{rig['local_api']}/token", {"key": "nope"}, {})[0] == 401
    assert urllib_http("POST", f"{rig['local_api']}/hub/children", {"radio": "zigbee", "address": "0xaabbccddee"},
                       {"Authorization": "Bearer nope"})[0] == 401
    bridge.close()


def test_lan_dashboard_copy(rig):
    site = rig["site"]
    out = rig["tmp"] / "site" / "dashboard.json"
    spec = {"site": site, "title": "Shop", "broker": "wss://iot.microscale.net/mqtt",
            "api": "https://iot.microscale.net/api", "pages": []}
    seen = []

    link = CloudLink({**rig_cfg(rig), "dashboard": {"out": str(out), "broker": "/mqtt"}},
                     http=lambda m, u, b, h: (seen.append((m, u, h)) or (200, dict(spec))) if "/s/" in u
                     else rig_http(rig)(m, u, b, h))
    link.session.login()
    link.site, link.hub_id = link.session.site, link.session.hub
    link._refresh_dashboard()
    got = json.loads(out.read_text())
    assert got["broker"] == "/mqtt" and got["lan"] is True and "api" not in got
    method, url, headers = seen[0]
    assert url == f"http://api.test/s/{site}/dashboard.json"
    assert headers["Authorization"] == f"Bearer {link.session.token}"     # the hub's token opens it
    link.stop()


def rig_http(rig):
    def http(method, url, body, headers):
        r = rig["client"].request(method, url[len(API):], json=body, headers=headers)
        return r.status_code, r.json()
    return http


def rig_cfg(rig) -> dict:
    r = rig["client"].post("/keys", json={"site": rig["site"], "device": "hub-02", "role": "hub"}, headers=AUTH)
    return {"hub": {"api": API, "key": r.json()["key"]},
            "local_broker": {"username": "hub", "password": "pw"},
            "local_api": {"listen": f"127.0.0.1:{_free_port()}", "key": "k"},
            "state_dir": str(rig["tmp"] / "state2")}
