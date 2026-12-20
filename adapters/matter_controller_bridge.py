"""Matter controller bridge (docs/radios.md §4): Matter devices, on Thread or Wi-Fi -> canonical topics.

Runs on the hub with a HUB KEY, beside the matter.js Matter server (matter-js/matterjs-server,
the controller Home Assistant uses; the Python Matter server was archived in June 2026). The
server commissions devices and keeps a subscription to each; this bridge speaks its WebSocket
API (ws://localhost:5580/ws) and never Matter itself. On Thread the server reaches devices
through the hub's OpenThread Border Router; on Wi-Fi directly.

  * Pairing: the dashboard writes the code on the device (the 11-digit manual code, or the QR
    text MT:...) to `ms/<site>/<hub>/main/hub.pair_code/cmd`. The bridge hands the server the
    hub's Thread network (from the border router) and Wi-Fi, then commissions the device. Acked
    ok once it is commissioned; refused `invalid_code`, `not_found`, `wrong_code`, `unreachable`
    (found but not reached in time), `untrusted` (its certificate is not accepted) or
    `device_error`. Forge's own Matter boards carry TEST certificates (vendor 0xFFF1, no CSA
    certification), which the server refuses unless it runs with `--enable-test-net-dcl`: the
    hub's server does.
  * Each Matter device is one child of the hub: `th-<6 hex>` on Thread, `mt-<6 hex>` on Wi-Fi or
    Ethernet, from the device's UniqueID. A Matter BRIDGE (a Hue or Aqara hub) gives one child
    per device behind it. Readings come from one table, schema/matter-clusters.yaml; a metric
    a device has on two endpoints (a 2-gang switch) goes on channels `ep1`, `ep2`.
  * Commands: `device.relay` becomes OnOff on / off, acked ok when the device reports the new
    state, `unreachable` if it has not in COMMAND_TIMEOUT_S (or the server cannot reach it),
    `device_error` if it refused. `device.name` writes the device's NodeLabel (Matter keeps 32
    bytes of it) and saves the name with the API.
  * No holds: Matter does not say which person pressed a switch, so a change made at the device
    or from another Matter controller is a reading only.

    python adapters/matter_controller_bridge.py matter_controller.yaml

Config (YAML):

    hub: { api: https://iot.microscale.net/api, key_file: /etc/microscale/hub.key }
    broker: { url: wss://iot.microscale.net/mqtt }
    matter_server: ws://localhost:5580/ws
    thread: { otbr: http://localhost:8081 }        # or { dataset: <hex operational dataset> }
    wifi: { ssid: Shop, password_file: /etc/microscale/wifi.psk }   # for Matter-over-Wi-Fi devices
    names_file: /var/lib/microscale/matter-names.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.request
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))

import yaml  # noqa: E402

from iotcore import schema  # noqa: E402
from iotcore.broker import connect_kwargs, make_client  # noqa: E402
from iotcore.hub import HubSession  # noqa: E402

TABLE_FILE = ROOT / "schema" / "matter-clusters.yaml"
COMMAND_TIMEOUT_S = 10.0
PAIR_TIMEOUT_S = 240.0             # finding the device (3 min) + commissioning it
ADAPTER = "matter_controller_bridge@0.1"

# Matter ids used outside the table
ROOT_EP = 0
C_DESCRIPTOR, C_BASIC, C_BRIDGED, C_NETWORK = 29, 40, 57, 49
A_DEVICE_TYPES, A_PARTS = 0, 3
A_VENDOR, A_PRODUCT_NAME, A_NODE_LABEL, A_SERIAL, A_REACHABLE, A_UNIQUE_ID = 1, 3, 5, 15, 17, 18
A_PRODUCT_ID = 4
A_FEATURE_MAP = 65532
NODE_LABEL_BYTES = 32

# the server's error codes (Python Matter Server compatible)
E_NODE_NOT_READY, E_NODE_NOT_RESOLVING, E_INVALID_ARGS = 3, 4, 8
PAIR_ERRORS = {"not-discovered": "not_found", "passcode-mismatch": "wrong_code",
               "invalid-payload": "invalid_code", "timeout": "unreachable",
               "attestation-rejected": "untrusted"}


# ---- the cluster -> metric table ----
def _matter_lux(v: float) -> float:
    return 0.0 if v <= 0 else round(10 ** ((v - 1) / 10000.0), 3)


def _energy_mwh(v: Any) -> float:
    e = v.get("energy", v.get("0")) if isinstance(v, dict) else None
    if e is None:
        raise ValueError("no energy in the measurement")
    return float(e) / 1000.0


CONVERSIONS: dict[str, Callable[[Any], Any]] = {
    "on_off": lambda v: "on" if v else "off",
    "occupied": lambda v: 1 if int(v) & 1 else 0,
    "contact": lambda v: "closed" if v else "open",
    "bool": lambda v: bool(v),
    "matter_lux": _matter_lux,
    "energy_mwh": _energy_mwh,
}


def load_table(path: Path = TABLE_FILE) -> dict[str, list[dict[str, Any]]]:
    raw = yaml.safe_load(path.read_text())
    return {k: (v if isinstance(v, list) else [v]) for k, v in raw.items()}


@dataclass(frozen=True)
class Mapping:
    metric: str
    convert: Callable[[Any], Any]          # Matter value -> canonical value (raises on a bad one)
    writable: bool = False


def mapping_for(table: dict[str, list[dict]], cluster_attr: str, device_types: set[int]) -> Mapping | None:
    for row in table.get(cluster_attr, []):
        when = row.get("when")
        if when and not device_types & set(when):
            continue
        if "convert" in row:
            fn = CONVERSIONS[row["convert"]]
        else:
            k = float(row.get("scale", 1))
            fn = (lambda v, k=k: round(float(v) * k, 6))
        return Mapping(row["metric"], fn, bool(row.get("writable")))
    return None


# ---- the Matter server's WebSocket API ----
class MatterError(RuntimeError):
    def __init__(self, code: int, details: str, reason: str | None = None):
        super().__init__(f"{details} (error {code}{', ' + reason if reason else ''})")
        self.code, self.details, self.reason = code, details, reason


class MatterConnection:
    """matter-server's WebSocket API: server_info on connect, numbered commands, events."""

    def __init__(self, url: str, on_event: Callable[[str, Any], None],
                 on_close: Callable[[], None] | None = None):
        self.url = url
        self._on_event, self._on_close = on_event, on_close
        self._ws = None
        self._next = 1
        self._waiting: dict[str, Future] = {}
        self._lock = threading.Lock()
        self.info: dict[str, Any] = {}

    def connect(self) -> None:
        from websockets.sync.client import connect
        self._ws = connect(self.url, max_size=None, open_timeout=15)
        self.info = json.loads(self._ws.recv(timeout=15))
        if "schema_version" not in self.info:
            raise MatterError(0, f"{self.url} is not a Matter server")
        if int(self.info.get("schema_version", 0)) < 11:
            raise MatterError(6, f"Matter server schema {self.info.get('schema_version')} is older than 11")
        threading.Thread(target=self._read, daemon=True, name="matter-ws").start()

    def _read(self) -> None:
        try:
            for raw in self._ws:
                msg = json.loads(raw)
                if "message_id" in msg:
                    fut = self._waiting.pop(str(msg["message_id"]), None)
                    if fut is None:
                        continue
                    if "error_code" in msg:
                        fut.set_exception(MatterError(int(msg["error_code"]), str(msg.get("details") or "failed"),
                                                      msg.get("reason")))
                    else:
                        fut.set_result(msg.get("result"))
                elif "event" in msg:
                    try:
                        self._on_event(msg["event"], msg.get("data"))
                    except Exception as e:  # noqa: BLE001 — one bad event must not kill the reader
                        print(f"matter: event {msg.get('event')} failed: {e!r}")
                elif "fabric_id" in msg:
                    self.info = msg
        except Exception as e:  # noqa: BLE001 — closed: the bridge reconnects
            print(f"matter: connection closed ({e!r})")
        for fut in list(self._waiting.values()):
            if not fut.done():
                fut.set_exception(MatterError(0, "connection closed"))
        self._waiting.clear()
        if self._on_close:
            self._on_close()

    def request(self, command: str, timeout: float = 30.0, **args: Any) -> Any:
        """Send one command and wait for its result. Never call from an event handler."""
        with self._lock:
            mid = str(self._next)
            self._next += 1
            fut: Future = Future()
            self._waiting[mid] = fut
            msg: dict[str, Any] = {"message_id": mid, "command": command}
            if args:
                msg["args"] = args
            self._ws.send(json.dumps(msg))
        return fut.result(timeout=timeout)

    def close(self) -> None:
        if self._ws is not None:
            self._ws.close()


# ---- reading a node's data ----
def _split(path: str) -> tuple[int, int, int]:
    ep, cl, at = path.split("/")
    return int(ep), int(cl), int(at)


def _device_types(attrs: dict[str, Any], ep: int) -> set[int]:
    out: set[int] = set()
    for row in attrs.get(f"{ep}/{C_DESCRIPTOR}/{A_DEVICE_TYPES}") or []:
        if isinstance(row, dict):
            dt = row.get("deviceType", row.get("0"))
            if dt is not None:
                out.add(int(dt))
    return out


def _endpoints(attrs: dict[str, Any]) -> set[int]:
    return {_split(k)[0] for k in attrs}


def _descendants(node: dict[str, Any], root: int) -> set[int]:
    """root and every endpoint under it, from endpoint_parents (schema 14+) or the PartsList."""
    attrs = node.get("attributes") or {}
    parents = node.get("endpoint_parents")
    if parents:
        kids: dict[int, list[int]] = {}
        for ep, parent in parents.items():
            kids.setdefault(int(parent), []).append(int(ep))
        out, todo = set(), [root]
        while todo:
            ep = todo.pop()
            if ep not in out:
                out.add(ep)
                todo.extend(kids.get(ep, []))
        return out
    return {root, *(int(p) for p in attrs.get(f"{root}/{C_DESCRIPTOR}/{A_PARTS}") or [])}


def _str(v: Any) -> str | None:
    return v.strip() if isinstance(v, str) and v.strip() else None


# ---- what the bridge keeps per child ----
@dataclass
class Point:
    endpoint: int
    cluster_attr: str                     # "6/0"
    channel: str
    mapping: Mapping


@dataclass
class Child:
    child: str
    address: str                          # UniqueID, or vendor/product/serial, or node/endpoint
    node_id: int
    root: int                             # 0, or the bridged endpoint
    radio: str                            # thread | matter
    label: str | None                     # NodeLabel as the device holds it
    model: str
    points: dict[str, Point] = field(default_factory=dict)       # "ep/cluster/attr" -> point
    online: bool = True

    @property
    def label_path(self) -> str:
        return f"0/{C_BASIC}/{A_NODE_LABEL}" if self.root == ROOT_EP else f"{self.root}/{C_BRIDGED}/{A_NODE_LABEL}"

    def channels(self) -> list[dict[str, Any]]:
        by: dict[str, set[str]] = {}
        for p in self.points.values():
            by.setdefault(p.channel, set()).add(p.mapping.metric)
        order = sorted(by, key=lambda c: (c != "main", c))
        return [{"id": c, "points": sorted(by[c])} for c in order]


def child_for_address(radio: str, address: str) -> str:
    prefix = "th" if radio == "thread" else "mt"            # historian/provision.RADIOS
    return f"{prefix}-{hashlib.sha1(address.encode()).hexdigest()[-6:]}"


def children_of(table: dict[str, list[dict]], node: dict[str, Any]) -> list[Child]:
    """The hub's children for one Matter node: the node itself, or each device behind a bridge."""
    attrs = node.get("attributes") or {}
    node_id = int(node["node_id"])
    features = attrs.get(f"{ROOT_EP}/{C_NETWORK}/{A_FEATURE_MAP}")
    feat = int(features) if isinstance(features, (int, float)) else 0
    radio = "thread" if feat & 2 else "matter"              # NetworkCommissioning: bit 1 = Thread
    eps = _endpoints(attrs)
    bridged = sorted(ep for ep in eps if any(k.startswith(f"{ep}/{C_BRIDGED}/") for k in attrs))

    def info(cluster: int, ep: int, attr: int) -> Any:
        return attrs.get(f"{ep}/{cluster}/{attr}")

    units: list[tuple[int, set[int]]] = []
    if bridged:
        units = [(ep, _descendants(node, ep)) for ep in bridged]
    else:
        units = [(ROOT_EP, eps)]
    out: list[Child] = []
    for root, members in units:
        cl = C_BASIC if root == ROOT_EP else C_BRIDGED
        ep = ROOT_EP if root == ROOT_EP else root
        uid = _str(info(cl, ep, A_UNIQUE_ID))
        serial = _str(info(cl, ep, A_SERIAL))
        if uid:
            address = uid
        elif serial:
            address = f"{info(C_BASIC, 0, A_VENDOR) or 'v'}:{info(cl, ep, A_PRODUCT_ID) or 'p'}:{serial}"
        else:
            address = f"node{node_id}" + (f"/{root}" if root else "")
        vendor = _str(info(cl, ep, A_VENDOR)) or (_str(info(C_BASIC, 0, A_VENDOR)) if root else None)
        product = _str(info(cl, ep, A_PRODUCT_NAME))
        model = " ".join(x for x in (vendor, product) if x) or "matter"
        found: list[tuple[str, int, str, Mapping]] = []
        for key in sorted(attrs, key=lambda k: _split(k)):
            e, c, a = _split(key)
            if e not in members:
                continue
            m = mapping_for(table, f"{c}/{a}", _device_types(attrs, e))
            if m is not None:
                found.append((key, e, f"{c}/{a}", m))
        if not found:
            continue
        per_metric: dict[str, set[int]] = {}
        for _, e, _, m in found:
            per_metric.setdefault(m.metric, set()).add(e)
        points = {key: Point(e, ca, "main" if len(per_metric[m.metric]) == 1 else f"ep{e}", m)
                  for key, e, ca, m in found}
        reachable = info(C_BRIDGED, root, A_REACHABLE) if root else True
        out.append(Child(child_for_address("matter" if root else radio, address), address, node_id, root,
                         "matter" if root else radio, _str(info(cl, ep, A_NODE_LABEL)), model, points,
                         bool(node.get("available", True)) and reachable is not False))
    return out


def normalise_code(raw: Any) -> str | None:
    """The code on a Matter device: 11 or 21 digits (dashes and spaces allowed) or MT:... QR text."""
    s = str(raw or "").strip()
    if s.upper().startswith("MT:") and len(s) > 3:
        return "MT:" + s[3:]
    digits = re.sub(r"[\s-]", "", s)
    if digits.isdigit() and len(digits) in (11, 21):
        return digits
    return None


class MatterControllerBridge:
    def __init__(self, cfg: dict[str, Any], *, http=None,  # noqa: ANN001 — tests inject
                 clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.RLock()
        self.table = load_table()
        hub = cfg.get("hub") or {}
        key = hub.get("key") or os.environ.get("HUB_KEY") or (
            Path(hub["key_file"]).read_text() if hub.get("key_file") else "")
        if not key.strip():
            raise SystemExit("the Matter bridge needs a hub key: hub.key, hub.key_file or HUB_KEY")
        self.hub = HubSession(hub["api"], key, http=http)
        self.hub.login()
        self.site, self.hub_id = self.hub.site, self.hub.hub
        self._server_url = cfg.get("matter_server") or "ws://localhost:5580/ws"
        self._thread = cfg.get("thread") or {}
        wifi = cfg.get("wifi") or {}
        self._wifi = None
        if wifi.get("ssid"):
            pw = wifi.get("password") or (Path(wifi["password_file"]).read_text().strip()
                                         if wifi.get("password_file") else "")
            self._wifi = (wifi["ssid"], pw)
        self._names_file = Path(cfg["names_file"]) if cfg.get("names_file") else None
        self.names: dict[str, str] = {}                # child -> the name it was given here
        if self._names_file and self._names_file.exists():
            self.names = json.loads(self._names_file.read_text())
        self.matter: MatterConnection | None = None

        b = cfg.get("broker") or {}
        self._broker = connect_kwargs(b.get("url"), b.get("host", "localhost"), int(b.get("port", 1883)))
        self._client = make_client(f"{self.site}.{self.hub_id}.matter", self._broker,
                                   username=self.hub.username, password=self.hub.token)
        self.hub.token_changed()
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message

        self.nodes: dict[int, dict[str, Any]] = {}     # node id -> the server's node data
        self.children: dict[str, Child] = {}
        self._by_path: dict[tuple[int, str], Child] = {}   # (node, "ep/cl/at") -> child
        self._announced: set[str] = set()
        self._pending: dict[tuple[int, int], list] = {}    # (node, ep) -> [child, point, value, cmd id, deadline]
        self._mseq: dict[tuple[str, str, str], int] = {}
        self._pair_lock = threading.Lock()
        self._down = threading.Event()

    # ---- run ----
    def start(self) -> None:
        self._client.connect(self._broker.host, self._broker.port, keepalive=30)
        self._client.loop_start()
        self._connect_matter()
        print(f"matter bridge: site={self.site} hub={self.hub_id} server={self.matter.info.get('sdk_version')} "
              f"children={sorted(self.children)}")

    def run(self) -> None:
        self.start()
        while True:
            self.tick()
            time.sleep(1.0)

    def _connect_matter(self) -> None:
        self._down.clear()
        self.matter = MatterConnection(self._server_url, self._on_event, self._down.set)
        self.matter.connect()
        nodes = self.matter.request("start_listening") or []
        with self._lock:
            self.nodes = {int(n["node_id"]): n for n in nodes}
        self._rebuild()
        try:
            self._give_networks()
        except Exception as e:  # noqa: BLE001 — pairing will say what is missing
            print(f"matter: could not give the server the networks: {e}")

    def _give_networks(self) -> None:
        dataset = self._thread.get("dataset")
        if not dataset and self._thread.get("otbr"):
            req = urllib.request.Request(self._thread["otbr"].rstrip("/") + "/node/dataset/active",
                                         headers={"Accept": "text/plain"})
            with urllib.request.urlopen(req, timeout=10) as r:      # noqa: S310 — the hub's own OTBR
                dataset = r.read().decode().strip()
        if dataset:
            self.matter.request("set_thread_dataset", dataset=dataset)
        if self._wifi:
            self.matter.request("set_wifi_credentials", ssid=self._wifi[0], credentials=self._wifi[1])

    def tick(self) -> None:
        if self._down.is_set():
            try:
                self._connect_matter()
            except Exception as e:  # noqa: BLE001 — the server restarting: next tick
                print(f"matter: reconnect failed ({e})")
        self.hub.renew()
        with self._lock:
            pending = [c for c in self.children.values() if not self.hub.covers(c.child)]
        for c in pending:
            try:
                self.hub.register(c.radio, c.address, child=c.child, model=c.model, name=self._name(c))
            except Exception as e:  # noqa: BLE001 — the API down: next tick
                print(f"hub: could not register {c.child}: {e}")
        if self.hub.token_changed():
            self._client.loop_stop()
            self._client.username_pw_set(self.hub.username, self.hub.token)
            try:
                self._client.reconnect()
            except OSError as e:
                print(f"hub: reconnect failed ({e}); the network loop keeps trying")
            self._client.loop_start()
        with self._lock:
            ready = [c for c in self.children.values()
                     if self.hub.covers(c.child) and c.child not in self._announced]
        for c in ready:
            self._announce(c)
        self._expire_commands()

    # ---- nodes -> children ----
    def _name(self, c: Child) -> str | None:
        return self.names.get(c.child) or c.label

    def _rebuild(self) -> None:
        with self._lock:
            built: dict[str, Child] = {}
            for node in self.nodes.values():
                for c in children_of(self.table, node):
                    if c.child in built:
                        print(f"matter: {c.address} would be {c.child} too; left out")
                        continue
                    built[c.child] = c
            old = self.children
            for cid, c in built.items():
                prev = old.get(cid)
                if prev is None:
                    continue
                if (self._name(prev), prev.channels(), prev.model) != (self._name(c), c.channels(), c.model):
                    self._announced.discard(cid)
                if prev.online != c.online and cid in self._announced:
                    self._client.publish(f"{self._base(c)}/$online", "true" if c.online else "false",
                                         qos=1, retain=True)
            for cid in set(old) - set(built):
                self._client.publish(f"ms/{self.site}/{cid}/$online", "false", qos=1, retain=True)
                self._client.unsubscribe(f"ms/{self.site}/{cid}/+/+/cmd")
                self._announced.discard(cid)
            self.children = built
            self._by_path = {(c.node_id, k): c for c in built.values() for k in c.points}

    # ---- canonical side ----
    def _base(self, c: Child) -> str:
        return f"ms/{self.site}/{c.child}"

    def _descriptor(self, c: Child) -> dict[str, Any]:
        desc = {"schema_version": schema.SCHEMA_VERSION, "device_id": c.child, "site": self.site,
                "model": c.model, "adapter": ADAPTER, "online": c.online, "name": self._name(c),
                "via": self.hub_id, "radio": c.radio, "address": c.address, "channels": c.channels()}
        return {k: v for k, v in desc.items() if v is not None}

    def _announce(self, c: Child) -> None:
        self._client.publish(f"{self._base(c)}/$meta", json.dumps(self._descriptor(c)), qos=1, retain=True)
        self._client.publish(f"{self._base(c)}/$online", "true" if c.online else "false", qos=1, retain=True)
        self._client.subscribe(f"{self._base(c)}/+/+/cmd", qos=1)
        self._announced.add(c.child)
        attrs = (self.nodes.get(c.node_id) or {}).get("attributes") or {}
        for key, p in c.points.items():
            if key in attrs:
                self._publish_point(c, p, attrs[key])

    def _on_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        client.subscribe(f"ms/{self.site}/{self.hub_id}/main/hub.pair_code/cmd", qos=1)
        with self._lock:
            ready = [c for c in self.children.values() if self.hub.covers(c.child)]
            self._announced.clear()
        for c in ready:
            self._announce(c)

    def _publish(self, c: Child, channel: str, metric: str, value: Any, *, cid: str | None = None) -> None:
        key = (c.child, channel, metric)
        self._mseq[key] = self._mseq.get(key, 0) + 1
        env = schema.build_envelope(metric, value, seq=self._mseq[key], cid=cid)
        self._client.publish(f"{self._base(c)}/{channel}/{metric}", json.dumps(env), qos=1, retain=True)

    def _publish_point(self, c: Child, p: Point, raw: Any, *, cid: str | None = None) -> bool:
        if raw is None:
            return False                                   # no reading yet
        try:
            value = p.mapping.convert(raw)
        except (ValueError, TypeError, KeyError):
            print(f"matter: {c.child} {p.endpoint}/{p.cluster_attr} = {raw!r} is not a {p.mapping.metric}")
            return False
        self._publish(c, p.channel, p.mapping.metric, value, cid=cid)
        return True

    # ---- the server's events (reader thread: never wait on the server here) ----
    def _on_event(self, event: str, data: Any) -> None:
        if event in ("node_added", "node_updated"):
            with self._lock:
                self.nodes[int(data["node_id"])] = data
            self._rebuild()
        elif event == "node_removed":
            with self._lock:
                self.nodes.pop(int(data), None)
            self._rebuild()
        elif event == "attribute_updated":
            node_id, path, value = int(data[0]), str(data[1]), data[2]
            with self._lock:
                node = self.nodes.get(node_id)
                if node is None:
                    return
                node.setdefault("attributes", {})[path] = value
                c = self._by_path.get((node_id, path))
            _, cl, at = _split(path)
            if c is None:
                if (cl, at) in ((C_BASIC, A_NODE_LABEL), (C_BRIDGED, A_NODE_LABEL), (C_BRIDGED, A_REACHABLE)) \
                        or cl == C_DESCRIPTOR:
                    self._rebuild()
                return
            if not self.hub.covers(c.child) or c.child not in self._announced:
                return
            p = c.points[path]
            if not self._finish(c, p, value):
                self._publish_point(c, p, value)
        elif event == "server_info_updated" and self.matter is not None and isinstance(data, dict):
            self.matter.info = data

    # ---- commands ----
    def _on_message(self, client, userdata, msg):  # noqa: ANN001
        parts = msg.topic.split("/")
        if len(parts) != 6 or parts[0] != "ms" or parts[5] != "cmd":
            return
        try:
            payload = json.loads(msg.payload)
        except ValueError:
            payload = msg.payload.decode(errors="replace").strip()
        if parts[2] == self.hub_id and parts[4] == "hub.pair_code":
            threading.Thread(target=self._pair, args=(payload,), daemon=True).start()
            return
        with self._lock:
            c = self.children.get(parts[2])
        if c is None:
            return
        # server commands wait for the device: off the MQTT thread, so readings keep flowing
        threading.Thread(target=self._command, args=(c, parts[3], parts[4], payload), daemon=True).start()

    def _ack(self, base: str, channel: str, metric: str, cid: str | None, ok: bool, err: str | None = None) -> None:
        if cid:
            self._client.publish(f"{base}/{channel}/{metric}/ack",
                                 json.dumps(schema.build_ack(cid, ok, err=err)), qos=1)

    def _command(self, c: Child, channel: str, metric: str, payload: Any) -> None:
        if metric == "device.name" and channel == "main":
            self._rename(c, payload)
            return
        try:
            value, meta = schema.parse_command(payload)
        except schema.SchemaError:
            return
        cid = meta.get("id")
        base = self._base(c)
        item = next(((k, p) for k, p in c.points.items() if p.channel == channel and p.mapping.metric == metric), None)
        if item is None or not item[1].mapping.writable:
            self._ack(base, channel, metric, cid, False, "not_writable")
            return
        key, p = item
        try:
            schema._check_commanded_value(metric, value)
        except schema.SchemaError:
            self._ack(base, channel, metric, cid, False, "out_of_range")
            return
        want = value == "on"
        attrs = (self.nodes.get(c.node_id) or {}).get("attributes") or {}
        if attrs.get(key) is want:
            self._publish(c, channel, metric, value, cid=cid)
            self._ack(base, channel, metric, cid, True)
            return
        with self._lock:
            self._pending[(c.node_id, p.endpoint)] = [c, p, want, cid, self._clock() + COMMAND_TIMEOUT_S]
        try:
            self.matter.request("device_command", timeout=COMMAND_TIMEOUT_S + 5, node_id=c.node_id,
                                endpoint_id=p.endpoint, cluster_id=6, command_name="on" if want else "off",
                                payload={})
        except Exception as e:  # noqa: BLE001
            with self._lock:
                row = self._pending.pop((c.node_id, p.endpoint), None)
            if row is not None:                               # not already acked by the report
                # not reached (asleep, out of the mesh) or the server gone: unreachable; refused: device_error
                reached = isinstance(e, MatterError) and e.code not in (E_NODE_NOT_READY, E_NODE_NOT_RESOLVING) \
                    and e.details != "connection closed"
                err = "device_error" if reached else "unreachable"
                print(f"matter: {c.child} OnOff {value} failed: {e}")
                self._ack(base, channel, metric, cid, False, err)

    def _finish(self, c: Child, p: Point, value: Any) -> bool:
        """The state a command asked for has arrived: publish it with the command's id and ack."""
        with self._lock:
            row = self._pending.get((c.node_id, p.endpoint))
            if row is None or p.cluster_attr != "6/0" or value is not row[2]:
                return False
            del self._pending[(c.node_id, p.endpoint)]
        cid = row[3]
        self._publish_point(c, p, value, cid=cid)
        self._ack(self._base(c), p.channel, p.mapping.metric, cid, True)
        return True

    def _expire_commands(self) -> None:
        now = self._clock()
        with self._lock:
            late = [(k, r) for k, r in self._pending.items() if r[4] <= now]
            for k, _ in late:
                del self._pending[k]
        for _, (c, p, _v, cid, _d) in late:
            self._ack(self._base(c), p.channel, p.mapping.metric, cid, False, "unreachable")

    def _rename(self, c: Child, payload: Any) -> None:
        value = payload.get("v") if isinstance(payload, dict) else payload
        name = " ".join(str(value or "").split())
        if not 0 < len(name) <= 40 or any(ch in name for ch in "/+#"):
            return
        label = name.encode()[:NODE_LABEL_BYTES].decode(errors="ignore").strip()
        try:
            res = self.matter.request("write_attribute", node_id=c.node_id, attribute_path=c.label_path, value=label)
            status = (res or [{}])[0].get("Status", 0) if isinstance(res, list) else 0
            if status:
                print(f"matter: {c.child} kept its own label (status {status}); the name is kept here")
        except Exception as e:  # noqa: BLE001 — a device that cannot be labelled still gets the name
            print(f"matter: could not write the label of {c.child}: {e}")
        with self._lock:
            self.names[c.child] = name
            if self._names_file:
                self._names_file.parent.mkdir(parents=True, exist_ok=True)
                self._names_file.write_text(json.dumps(self.names, indent=1, sort_keys=True))
            self._announced.discard(c.child)                  # the next tick republishes $meta
        if self.hub.covers(c.child):
            try:
                self.hub.register(c.radio, c.address, child=c.child, name=name)
            except Exception as e:  # noqa: BLE001
                print(f"hub: could not save the name of {c.child}: {e}")

    # ---- pairing ----
    def _pair(self, payload: Any) -> None:
        base, metric = f"ms/{self.site}/{self.hub_id}", "hub.pair_code"
        try:
            value, meta = schema.parse_command(payload)
        except schema.SchemaError:
            return
        cid = meta.get("id")
        code = normalise_code(value)
        if code is None:
            self._ack(base, "main", metric, cid, False, "invalid_code")
            return
        with self._pair_lock:                                  # one device at a time
            try:
                self._give_networks()
            except Exception as e:  # noqa: BLE001 — a Wi-Fi or on-network device needs none
                print(f"matter: could not give the server the networks: {e}")
            network_only = not self.matter.info.get("bluetooth_enabled", False)
            try:
                node = self.matter.request("commission_with_code", timeout=PAIR_TIMEOUT_S + 30, code=code,
                                           network_only=network_only, discovery_timeout_s=PAIR_TIMEOUT_S)
            except MatterError as e:
                err = PAIR_ERRORS.get(e.reason or "", "invalid_code" if e.code == E_INVALID_ARGS else "device_error")
                print(f"matter: pairing failed: {e}")
                self._ack(base, "main", metric, cid, False, err)
                return
            except Exception as e:  # noqa: BLE001 — the server went away, or took too long
                print(f"matter: pairing failed: {e!r}")
                self._ack(base, "main", metric, cid, False, "unreachable")
                return
        if isinstance(node, dict) and "node_id" in node:
            with self._lock:
                self.nodes[int(node["node_id"])] = node
            self._rebuild()
            print(f"matter: paired node {node['node_id']}: "
                  f"{[c.child for c in children_of(self.table, node)] or 'nothing the table knows'}")
        self._ack(base, "main", metric, cid, True)


def main() -> None:
    ap = argparse.ArgumentParser(description="Microscale Matter controller bridge")
    ap.add_argument("config", type=Path)
    args = ap.parse_args()
    cfg = yaml.safe_load(args.config.read_text())
    while True:
        try:
            MatterControllerBridge(cfg).run()
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001 — the Matter server or the API not up yet
            print(f"matter bridge: {e!r}; starting again in 30 s")
            time.sleep(30)


if __name__ == "__main__":
    main()
