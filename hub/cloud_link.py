"""Cloud link (docs/hub.md, docs/radios.md §6a): the one program on a hub that talks to the cloud.

Everything else on the hub (the Zigbee, Thread/Matter and LoRa bridges, HEM, the scheduler and
the LAN dashboard) talks only to the hub's own broker, so the site keeps working when the
internet is down. This program:

  * holds the hub key, and trades it for the broker token that covers the hub and its children;
  * answers the bridges on the hub's own copy of the provisioning API (POST /token,
    POST/GET/DELETE /hub/children), so a bridge runs unchanged with `hub.api` pointed here.
    A device paired with the internet down is a child at once: its id follows the same rule as
    the cloud's (sdk iotcore.hub.child_id), and it is registered with the cloud when it returns;
  * carries everything devices publish on the hub up to the cloud. With the cloud out of reach,
    readings go to a spool on disk (sqlite: it survives a power cut) and are replayed on
    reconnect, oldest first, marked q:stale; then each topic's latest value is sent as it is;
  * carries commands from the cloud down. The cloud session is a clean one, so a command sent
    while the hub was offline is never delivered late, and a redelivered command (same id) is
    dropped: nothing is applied twice. Commands sent on the hub itself (the LAN dashboard,
    HEM, the scheduler) stay on the hub;
  * owns the hub's own $meta, $online and hub.children, on both brokers;
  * keeps a LAN copy of the site's dashboard spec, pointed at the hub's broker.

    python -m hub.cloud_link /config/hub.yaml

Config (deploy/hub/README.md has the whole file):

    hub: { api: https://iot.microscale.net/api, key_file: /config/hub.key }
    cloud_broker: { url: wss://iot.microscale.net/mqtt }
    local_broker: { url: mqtt://127.0.0.1:1883, username: hub, password_file: /config/secrets/hub.pw }
    local_api: { listen: 127.0.0.1:8091, key_file: /config/secrets/local.key }
    state_dir: /data
    radios: [zigbee, thread, lora]          # written by `python -m hub.setup`
    dashboard: { out: /srv/site/dashboard.json, broker: /mqtt }
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk"))

import yaml  # noqa: E402

from iotcore import schema  # noqa: E402
from iotcore.broker import connect_kwargs, make_client  # noqa: E402
from iotcore.hub import ID_RE, RADIOS, Http, HubError, HubSession, child_id, urllib_http  # noqa: E402

VERSION = "0.1"
SPOOL_MAX_ROWS = 200_000            # ~50 MB; the oldest go first when a long outage fills it
REPLAY_BATCH = 200                  # spooled readings sent per pass
DEDUPE_KEEP = 2000                  # command ids remembered
DASHBOARD_EVERY_S = 3600.0
CLAIM_EVERY_S = 30.0                # a hub waiting to be claimed asks this often
LAN_EVERY_S = 6 * 3600.0            # the LAN dashboard report is sent again this often (and on change)
LAN_CHECK_S = 300.0                 # how often the hub looks at its own address
LOCAL_TOKEN_TTL = 365 * 86400       # the hub's own broker: the password never expires


def _read(path: str | None) -> str:
    """A secret from a file; "" when there is none yet (a hub from stock has no key file)."""
    try:
        return Path(path).read_text().strip() if path else ""
    except FileNotFoundError:
        return ""


def _secret(cfg: dict, name: str) -> str:
    return (cfg.get(name) or os.environ.get(f"HUB_{name.upper()}") or
            _read(cfg.get(f"{name}_file")))


# ── the spool ────────────────────────────────────────────────────────────────

class Spool:
    """Readings that could not go up, oldest first, on disk."""

    def __init__(self, path: Path, max_rows: int = SPOOL_MAX_ROWS):
        self.max_rows = max_rows
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS spool (id INTEGER PRIMARY KEY, topic TEXT, "
                         "payload TEXT, device TEXT)")
        self._lock = threading.Lock()
        self.dropped = 0

    def add(self, topic: str, payload: str, device: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO spool (topic, payload, device) VALUES (?, ?, ?)",
                             (topic, payload, device))
            n = self._db.execute("SELECT count(*) FROM spool").fetchone()[0]
            if n > self.max_rows:
                cut = n - self.max_rows
                self._db.execute("DELETE FROM spool WHERE id IN "
                                 "(SELECT id FROM spool ORDER BY id LIMIT ?)", (cut,))
                self.dropped += cut

    def batch(self, n: int, after: int = 0) -> list[tuple[int, str, str, str]]:
        with self._lock:
            return self._db.execute("SELECT id, topic, payload, device FROM spool WHERE id > ? "
                                    "ORDER BY id LIMIT ?", (after, n)).fetchall()

    def remove(self, ids: list[int]) -> None:
        if not ids:
            return
        with self._lock:
            self._db.executemany("DELETE FROM spool WHERE id = ?", [(i,) for i in ids])

    def drop_device(self, device: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM spool WHERE device = ?", (device,))

    def __len__(self) -> int:
        with self._lock:
            return self._db.execute("SELECT count(*) FROM spool").fetchone()[0]


# ── the hub's own copy of the provisioning API ───────────────────────────────

class _Api(BaseHTTPRequestHandler):
    link: "CloudLink"

    def log_message(self, *a):  # noqa: ANN002
        pass

    def _reply(self, status: int, body: Any) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            body = None
        return body if isinstance(body, dict) else {}

    def _authorised(self) -> bool:
        if self.headers.get("Authorization") == f"Bearer {self.link.local_password}":
            return True
        self._reply(401, {"detail": "bad token"})
        return False

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path.rstrip("/")
        if path.endswith("/token"):
            body = self._body()
            if body.get("key") != self.link.local_key:
                return self._reply(401, {"detail": "unknown key"})
            status, reply = self.link.local_token()
            return self._reply(status, reply)
        if path.endswith("/hub/children"):
            if self._authorised():
                status, reply = self.link.local_register(self._body())
                self._reply(status, reply)
            return
        self._reply(404, {"detail": "not found"})

    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path.rstrip("/")
        if path.endswith("/hub/children"):
            if self._authorised():
                self._reply(200, self.link.local_children())
            return
        if path.endswith("/health"):
            return self._reply(200, self.link.health())
        self._reply(404, {"detail": "not found"})

    def do_DELETE(self):  # noqa: N802
        path = urlparse(self.path).path.rstrip("/")
        head, _, child = path.rpartition("/")
        if head.endswith("/hub/children") and self._authorised():
            status, reply = self.link.local_remove(child)
            self._reply(status, reply)
        elif not head.endswith("/hub/children"):
            self._reply(404, {"detail": "not found"})


# ── the link ─────────────────────────────────────────────────────────────────

class CloudLink:
    def __init__(self, cfg: dict, *, http: Http | None = None,
                 clock: Callable[[], float] = time.time):
        self.cfg = cfg
        self._clock = clock
        self._lock = threading.RLock()
        hub = cfg.get("hub") or {}
        key = hub.get("key") or os.environ.get("HUB_KEY") or _read(hub.get("key_file"))
        self.api = hub.get("api", "https://iot.microscale.net/api").rstrip("/")
        self._http = http or urllib_http
        # a hub from stock has no key yet, only its factory secret: it collects its key once a
        # customer or partner claims it by the code on its label (docs/hub.md)
        self._key_file = Path(hub["key_file"]) if hub.get("key_file") else None
        self._factory = self._load(Path(hub["factory_file"]), None) if hub.get("factory_file") else None
        self._claim_at = 0.0
        self.claim_state = "claimed" if key else "waiting"
        if not key and not (self._factory and self._key_file):
            raise SystemExit("the cloud link needs the hub key (hub.key, hub.key_file or HUB_KEY), or a "
                             "factory_file and a key_file to collect one into once the hub is claimed")
        self.session: HubSession | None = HubSession(self.api, key, http=self._http, clock=clock) if key else None

        self.state = Path(cfg.get("state_dir", "/data"))
        self.state.mkdir(parents=True, exist_ok=True)
        self.spool = Spool(self.state / "spool.sqlite", int(cfg.get("spool_max_rows", SPOOL_MAX_ROWS)))
        self._children_file = self.state / "children.json"
        self.children: dict[str, dict] = self._load(self._children_file, {})
        self._identity_file = self.state / "identity.json"
        ident = self._load(self._identity_file, {})
        self.site: str | None = ident.get("site")
        self.hub_id: str | None = ident.get("hub")
        self._seen_ids: dict[str, float] = {}           # command id -> when it came down
        self.radios = [r for r in (cfg.get("radios") or []) if r]

        local_api = cfg.get("local_api") or {}
        self.local_key = _secret(local_api, "key")
        self.local_listen = local_api.get("listen", "127.0.0.1:8091")
        lb = cfg.get("local_broker") or {}
        self.local_user = lb.get("username", "hub")
        self.local_password = lb.get("password") or _read(lb.get("password_file"))
        if not (self.local_key and self.local_password):
            raise SystemExit("the cloud link needs local_api.key(_file) and local_broker.password(_file): "
                             "run `python -m hub.setup` first")
        self._local_broker = connect_kwargs(lb.get("url"), lb.get("host", "127.0.0.1"), int(lb.get("port", 1883)))
        cb = cfg.get("cloud_broker") or {}
        self._cloud_broker = connect_kwargs(cb.get("url", "wss://iot.microscale.net/mqtt"),
                                            cb.get("host", ""), int(cb.get("port", 443)))
        dash = cfg.get("dashboard") or {}
        self._dash_out = Path(dash["out"]) if dash.get("out") else None
        self._dash_broker = dash.get("broker", "/mqtt")
        self._dash_url = dash.get("url")
        self._dash_at = 0.0
        # where the LAN dashboard is (docs/hub.md "The LAN dashboard"): told to the cloud for Forge
        lan = cfg.get("lan") or {}
        self._lan_host = lan.get("host") or os.environ.get("HUB_HOSTNAME") or None
        self._lan_code_file = lan.get("code_file")
        self._lan_sent: tuple[dict, float] | None = None    # what was sent, when
        self._lan_at = 0.0

        self._local = None                              # paho clients, made in start()
        self._cloud = None
        self.cloud_up = False
        self._cache: dict[str, tuple[str, bool]] = {}   # topic -> (payload, retained) last seen
        self._inflight: dict[int, int] = {}             # mid -> spool row id
        self._replay_after = 0
        self._flush_cache = False                       # resend latest values once the spool is sent
        self._cloud_children: set[str] = set()          # what the connected token covers
        self._server: ThreadingHTTPServer | None = None
        self._stop = threading.Event()

    # ---- state on disk ----
    @staticmethod
    def _load(path: Path, default: Any) -> Any:
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return default

    @staticmethod
    def _save(path: Path, data: Any) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        tmp.replace(path)

    def _save_children(self) -> None:
        self._save(self._children_file, self.children)

    # ---- the local API ----
    def _token_body(self) -> dict:
        return {"role": "hub", "site": self.site, "device": self.hub_id,
                "username": self.local_user, "token": self.local_password,
                "children": sorted(c for c, d in self.children.items()
                                   if not d.get("refused") and not d.get("removed")),
                "expires_in": LOCAL_TOKEN_TTL}

    def local_token(self) -> tuple[int, dict]:
        with self._lock:
            if not self.site:
                why = ("the hub is not claimed yet: claim it with the code on its label"
                       if self.session is None else
                       "the hub has not reached the cloud yet: it needs the internet once, to learn its site")
                return 503, {"detail": why}
            return 200, self._token_body()

    def local_register(self, body: dict) -> tuple[int, dict]:
        radio, address = body.get("radio"), body.get("address")
        if radio not in RADIOS:
            return 422, {"detail": f"radio must be one of {', '.join(RADIOS)}"}
        try:
            child = body.get("child") or child_id(radio, address)
        except ValueError as e:
            return 422, {"detail": str(e)}
        if not ID_RE.match(child):
            return 422, {"detail": "child must be 1-63 characters of a-z, 0-9, '-' or '_'"}
        with self._lock:
            if not self.site:
                return 503, {"detail": "the hub has not reached the cloud yet"}
            if child == self.hub_id:
                return 422, {"detail": "a hub cannot be its own child"}
            row = self.children.get(child, {})
            if row.get("refused"):
                return 409, {"detail": row["refused"]}
            new = {"radio": radio, "address": address,
                   "model": body.get("model") or row.get("model"),
                   "name": body.get("name") or row.get("name")}
            if {k: row.get(k) for k in new} != new or not row or row.get("removed"):
                row = {k: v for k, v in row.items() if k != "removed"}
                self.children[child] = {**row, **new, "synced": False}
                self._save_children()
            self._publish_hub_children()
            return 201, {"child": child, **self._token_body()}

    def local_children(self) -> list[dict]:
        with self._lock:
            return [{"child": c, **{k: d.get(k) for k in ("radio", "address", "model", "name")},
                     "cloud": "refused" if d.get("refused") else ("yes" if d.get("synced") else "pending")}
                    for c, d in sorted(self.children.items()) if not d.get("removed")]

    def local_remove(self, child: str) -> tuple[int, dict]:
        with self._lock:
            row = self.children.get(child)
            if not row or row.get("removed"):
                return 404, {"detail": f"{child} is not a child of {self.hub_id}"}
            row["removed"], row["synced"] = True, False
            self._save_children()
            self.spool.drop_device(child)
            self._publish_hub_children()
            return 200, {"site": self.site, "hub": self.hub_id, "child": child, "removed": True,
                         **self._token_body()}

    def health(self) -> dict:
        with self._lock:
            return {"site": self.site, "hub": self.hub_id, "cloud": self.cloud_up, "claim": self.claim_state,
                    "spooled": len(self.spool), "dropped": self.spool.dropped,
                    "children": len([c for c in self.children.values() if not c.get("removed")]),
                    "pending": sorted(c for c, d in self.children.items() if not d.get("synced"))}

    # ---- the cloud side: token and children ----
    def _cloud_sync(self) -> None:
        """Log in or renew, then tell the cloud about children added or removed on the hub."""
        if not self.session.renew() or not self.session.token or not self.session.site:
            if self._factory and self._key_file and (self.session.revoked or not self.session.token):
                # the key is refused (the hub was released, or claimed again): back to the claim
                self._collect_key()
            return                                  # offline, or between login retries
        with self._lock:
            if (self.site, self.hub_id) != (self.session.site, self.session.hub):
                if self.site and self.site != self.session.site:
                    print(f"cloud link: the hub key is now for {self.session.site}/{self.session.hub}, "
                          f"was {self.site}/{self.hub_id}")
                self.site, self.hub_id = self.session.site, self.session.hub
                self._save(self._identity_file, {"site": self.site, "hub": self.hub_id})
            todo = [(c, dict(d)) for c, d in self.children.items() if not d.get("synced")]
        for child, row in todo:
            try:
                if row.get("removed"):
                    self.session.unregister(child)
                    with self._lock:
                        self.children.pop(child, None)
                else:
                    got = self.session.register(row["radio"], row.get("address"), child=child,
                                                model=row.get("model"), name=row.get("name"))
                    with self._lock:
                        if got is None:
                            why = self.session.refused.get(row.get("address") or "", "refused by the cloud")
                            self.children[child]["refused"] = why
                            self.spool.drop_device(child)
                        self.children[child]["synced"] = True
            except HubError as e:
                if e.status == 401:
                    self.session.token = None        # revoked or expired: log in again next pass
                print(f"cloud link: could not sync {child} ({e}); will retry")
                break
            except OSError as e:
                print(f"cloud link: the cloud is out of reach ({e})")
                break
            finally:
                with self._lock:
                    self._save_children()
        if self.session.token_changed() or self._cloud is None:
            self._connect_cloud()

    # ---- MQTT ----
    def _connect_cloud(self) -> None:
        old = self._cloud
        client = make_client(f"{self.site}.{self.hub_id}.link", self._cloud_broker,
                             username=self.session.username, password=self.session.token,
                             clean_session=True)
        client.will_set(f"ms/{self.site}/{self.hub_id}/$online", "false", qos=1, retain=True)
        client.on_connect = self._on_cloud_connect
        client.on_disconnect = self._on_cloud_disconnect
        client.on_message = self._on_cloud_message
        client.on_publish = self._on_cloud_publish
        self._cloud = client
        if old is not None:
            # a new token covers new children: the broker reads them from the token alone
            old.on_disconnect = None
            old.loop_stop()
            try:
                old.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self.cloud_up = False
        client.connect_async(self._cloud_broker.host, self._cloud_broker.port, keepalive=30)
        client.loop_start()

    def _on_cloud_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        if rc != 0:
            print(f"cloud link: the cloud broker refused us (rc={rc})")
            return
        with self._lock:
            self._cloud_children = set(self.session.children)
            self._inflight.clear()
            self._replay_after = 0
            self._flush_cache = True
            self.cloud_up = True
            devices = [self.hub_id, *sorted(self._cloud_children)]
        for d in devices:
            client.subscribe(f"ms/{self.site}/{d}/+/+/cmd", qos=1)
        self._publish_own(client)
        print(f"cloud link: up as {self.site}/{self.hub_id} with {len(devices) - 1} children; "
              f"{len(self.spool)} readings to replay")

    def _on_cloud_disconnect(self, client, userdata, rc):  # noqa: ANN001
        with self._lock:
            if client is self._cloud and self.cloud_up:
                self.cloud_up = False
                print("cloud link: the cloud is out of reach; readings go to the spool")

    def _on_cloud_publish(self, client, userdata, mid):  # noqa: ANN001
        with self._lock:
            row = self._inflight.pop(mid, None)
        if row is not None:
            self.spool.remove([row])

    def _on_cloud_message(self, client, userdata, msg):  # noqa: ANN001
        """A command from the cloud: once, and only while it is current."""
        payload = msg.payload.decode(errors="replace")
        try:
            body = json.loads(payload)
        except ValueError:
            body = payload
        if isinstance(body, dict):
            cid, exp = body.get("id"), body.get("exp")
            if isinstance(exp, (int, float)) and exp < self._clock() * 1000:
                print(f"cloud link: dropped an expired command on {msg.topic}")
                return
            if cid:
                with self._lock:
                    if cid in self._seen_ids:
                        return
                    self._seen_ids[cid] = self._clock()
                    if len(self._seen_ids) > DEDUPE_KEEP:
                        for old in sorted(self._seen_ids, key=self._seen_ids.get)[:DEDUPE_KEEP // 4]:
                            self._seen_ids.pop(old, None)
        if self._local is not None:
            self._local.publish(msg.topic, msg.payload, qos=1, retain=False)

    def _connect_local(self) -> None:
        client = make_client(f"{self.site}.{self.hub_id}.link", self._local_broker,
                             username=self.local_user, password=self.local_password)
        client.will_set(f"ms/{self.site}/{self.hub_id}/$online", "false", qos=1, retain=True)
        client.on_connect = self._on_local_connect
        client.on_message = self._on_local_message
        self._local = client
        client.connect_async(self._local_broker.host, self._local_broker.port, keepalive=30)
        client.loop_start()

    def _on_local_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        if rc != 0:
            print(f"cloud link: the hub's broker refused us (rc={rc})")
            return
        client.subscribe(f"ms/{self.site}/#", qos=1)
        self._publish_own(client)

    def _hub_meta(self) -> dict:
        points = ["hub.children"]
        if "zigbee" in self.radios:
            points.append("hub.permit_join")
        if "thread" in self.radios:
            points.append("hub.pair_code")
        return {"schema_version": schema.SCHEMA_VERSION, "device_id": self.hub_id, "site": self.site,
                "model": "microscale.hub", "adapter": f"cloud_link@{VERSION}", "role": "gateway",
                "online": True, "radios": self.radios,
                "channels": [{"id": "main", "points": points}]}

    def _publish_own(self, client) -> None:  # noqa: ANN001
        base = f"ms/{self.site}/{self.hub_id}"
        client.publish(f"{base}/$meta", json.dumps(self._hub_meta()), qos=1, retain=True)
        client.publish(f"{base}/$online", "true", qos=1, retain=True)
        self._publish_hub_children(client)

    def _publish_hub_children(self, only=None) -> None:  # noqa: ANN001
        if not self.site:
            return
        n = len([c for c, d in self.children.items() if not d.get("removed") and not d.get("refused")])
        env = json.dumps(schema.build_envelope("hub.children", n))
        topic = f"ms/{self.site}/{self.hub_id}/main/hub.children"
        for c in ([only] if only is not None else [self._local, self._cloud if self.cloud_up else None]):
            if c is not None:
                c.publish(topic, env, qos=1, retain=True)

    def _on_local_message(self, client, userdata, msg):  # noqa: ANN001
        parts = msg.topic.split("/")
        if len(parts) < 4 or parts[0] != "ms" or parts[1] != self.site:
            return
        device, last = parts[2], parts[-1]
        payload = msg.payload.decode(errors="replace")
        if last == "cmd":
            return                                  # commands made on the hub stay on the hub
        if device == self.hub_id and len(parts) == 4:
            # the hub's own $meta/$online are ours; a bridge's copy (it thinks it is the hub's
            # only program) or a bridge's will is put back
            mine = json.dumps(self._hub_meta()) if last == "$meta" else "true"
            if last in ("$meta", "$online") and payload != mine:
                client.publish(msg.topic, mine, qos=1, retain=True)
            return
        if device == self.hub_id and last == "hub.children":
            return
        with self._lock:
            known = device == self.hub_id or (
                device in self.children and not self.children[device].get("removed")
                and not self.children[device].get("refused"))
            if not known:
                return                              # not a child: nothing of ours to carry
            is_reading = len(parts) == 5 and not last.startswith("$")
            if is_reading or last in ("$meta", "$online"):
                self._cache[msg.topic] = (payload, True)    # readings and announcements are retained
            covered = device == self.hub_id or device in self._cloud_children
            up = self.cloud_up and covered
            cloud = self._cloud
        if up:
            cloud.publish(msg.topic, msg.payload, qos=1, retain=bool(msg.retain) or is_reading)
        elif is_reading and not msg.retain:
            # a fresh reading with nowhere to go yet: the cloud is out of reach, or the device
            # was paired a moment ago and is not on the token yet (a retained one is a copy the
            # broker kept, sent again with the latest values)
            self.spool.add(msg.topic, payload, device)

    # ---- the loop ----
    def _replay(self) -> None:
        """Send spooled readings, oldest first, marked stale; once empty, each topic's latest."""
        with self._lock:
            if not self.cloud_up or len(self._inflight) > REPLAY_BATCH:
                return
            covered, after, cloud = set(self._cloud_children) | {self.hub_id}, self._replay_after, self._cloud
        rows = self.spool.batch(REPLAY_BATCH, after)
        for row_id, topic, payload, device in rows:
            with self._lock:
                self._replay_after = row_id
            if device not in covered:
                with self._lock:
                    waiting = device in self.children and not self.children[device].get("synced")
                if not waiting:
                    self.spool.remove([row_id])     # refused or removed: it never will go
                continue
            try:
                env = json.loads(payload)
                if isinstance(env, dict):
                    env.setdefault("q", "stale")
                    payload = json.dumps(env)
            except ValueError:
                pass
            info = cloud.publish(topic, payload, qos=1, retain=False)
            with self._lock:
                self._inflight[info.mid] = row_id
        with self._lock:
            done = not rows and not self._inflight and self._flush_cache
            if done:
                self._flush_cache = False
        if done:
            with self._lock:
                pending = [(t, p, r) for t, (p, r) in self._cache.items()
                           if t.split("/")[2] in covered]
            for topic, payload, retain in pending:
                cloud.publish(topic, payload, qos=1, retain=retain)

    def _refresh_dashboard(self) -> None:
        if not self._dash_out or not self.session.token or self._clock() < self._dash_at:
            return
        self._dash_at = self._clock() + DASHBOARD_EVERY_S
        origin = "{0.scheme}://{0.netloc}".format(urlparse(self.api))
        url = self._dash_url or f"{origin}/s/{self.site}/dashboard.json"
        try:
            status, spec = self._http("GET", url, None, {"Authorization": f"Bearer {self.session.token}"})
        except OSError as e:
            print(f"cloud link: could not fetch the dashboard ({e})")
            self._dash_at = self._clock() + 60
            return
        if status != 200 or not isinstance(spec, dict):
            print(f"cloud link: the dashboard fetch answered {status}")
            return
        spec["broker"] = self._dash_broker       # the hub's own broker, through the LAN web server
        spec["lan"] = True
        spec.pop("api", None)                    # history stays in the cloud; the card says so
        self._dash_out.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._dash_out.with_suffix(".tmp")
        tmp.write_text(json.dumps(spec))
        tmp.replace(self._dash_out)

    def _collect_key(self) -> None:
        """No key yet: ask, with the factory secret, whether the hub has been claimed."""
        if self._clock() < self._claim_at:
            return
        self._claim_at = self._clock() + CLAIM_EVERY_S
        try:
            status, reply = self._http("POST", f"{self.api}/hub/claim",
                                       {"serial": self._factory["serial"], "secret": self._factory["secret"]}, {})
        except OSError as e:
            print(f"cloud link: waiting to be claimed; the cloud is out of reach ({e})")
            return
        if status == 202:
            if self.claim_state != "waiting":
                print(f"cloud link: hub {self._factory['serial']} is waiting to be claimed")
            self.claim_state = "waiting"
            return
        if status != 200 or not isinstance(reply, dict) or not reply.get("key"):
            self.claim_state = f"refused ({status})"
            self._claim_at = self._clock() + 600
            why = reply.get("detail") if isinstance(reply, dict) else reply
            print(f"cloud link: the cloud would not give this hub a key ({status}: {why})")
            return
        self._key_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._key_file.with_suffix(".tmp")
        tmp.write_text(reply["key"] + "\n")
        tmp.chmod(0o600)
        tmp.replace(self._key_file)
        self.session = HubSession(self.api, reply["key"], http=self._http, clock=self._clock)
        self.claim_state = "claimed"
        print(f"cloud link: claimed into {reply['site']} as {reply['device']}; key saved")

    # ---- the LAN dashboard ----
    def _lan_addresses(self) -> list[str]:
        """The hub's address on the site's network: the one a packet to the cloud would leave
        from (a UDP connect sends nothing)."""
        host = urlparse(self.api).hostname or "iot.microscale.net"
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((host, 443))
                ip = s.getsockname()[0]
        except OSError:
            return []
        return [] if ip.startswith("127.") or ip == "0.0.0.0" else [ip]

    def lan_report(self) -> dict:
        code = _read(self._lan_code_file) if self._lan_code_file else ""
        return {"host": self._lan_host, "addresses": self._lan_addresses(), "code": code or None}

    def _report_lan(self) -> None:
        """Tell the cloud where the LAN dashboard is: after logging in, when it changes, and
        every few hours so Forge knows it is current."""
        now = self._clock()
        if now < self._lan_at or not (self.session and self.session.token):
            return
        self._lan_at = now + LAN_CHECK_S
        report = self.lan_report()
        if not (report["host"] or report["addresses"]):
            return
        if self._lan_sent and self._lan_sent[0] == report and now - self._lan_sent[1] < LAN_EVERY_S:
            return
        try:
            status, reply = self._http("PUT", f"{self.api}/hub/lan", report,
                                       {"Authorization": f"Bearer {self.session.token}"})
        except OSError:
            return
        if status == 200:
            self._lan_sent = (report, now)
        else:
            print(f"cloud link: the cloud did not take the LAN dashboard address ({status})")

    def tick(self) -> None:
        if self.session is None:
            self._collect_key()
            if self.session is None:
                return
        try:
            self._cloud_sync()
        except OSError as e:
            print(f"cloud link: the cloud is out of reach ({e})")
        if self.site and self._local is None:
            self._connect_local()
        self._replay()
        self._refresh_dashboard()
        self._report_lan()

    def start(self) -> None:
        host, _, port = self.local_listen.rpartition(":")
        handler = type("Api", (_Api,), {"link": self})
        self._server = ThreadingHTTPServer((host or "127.0.0.1", int(port)), handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        if self.site:
            self._connect_local()                   # known site: the hub works before the cloud answers

    def stop(self) -> None:
        self._stop.set()
        for c in (self._cloud, self._local):
            if c is not None:
                c.on_disconnect = None
                c.loop_stop()
                try:
                    c.disconnect()
                except Exception:  # noqa: BLE001
                    pass
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    def run(self, every: float = 1.0) -> None:
        self.start()
        while not self._stop.is_set():
            self.tick()
            self._stop.wait(every)


def main() -> None:
    ap = argparse.ArgumentParser(description="Microscale hub cloud link")
    ap.add_argument("config", type=Path)
    args = ap.parse_args()
    link = CloudLink(yaml.safe_load(args.config.read_text()) or {})
    try:
        link.run()
    except KeyboardInterrupt:
        link.stop()


if __name__ == "__main__":
    main()
