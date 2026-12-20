"""Home Assistant bridge (docs/radios.md §6c): a customer's Home Assistant -> canonical topics.

Runs as the "Microscale IoT core" Home Assistant add-on (deploy/ha-addon/), or anywhere that
can reach Home Assistant, with a HUB KEY. Home Assistant already talks to the radios (ZHA or
Zigbee2MQTT, Matter/Thread, Wi-Fi integrations), so this bridge reads HA's own domain, device
class and unit — one table, schema/ha-classes.yaml — and never a radio message.

  * Nothing is sent by default. The customer puts the label "Microscale" (config: `label`) on a
    device or an entity in Home Assistant; a labelled device sends every entity it has that the
    table knows (not its config entities), a labelled entity sends itself. Labels added or
    removed later are picked up without a restart.
  * Each Home Assistant device is one child of the hub: `ha-<last 6 hex of HA's device id>`.
    An entity with no device is a child of its own. A metric a device has twice (a 2-gang
    switch) goes on channels named after the entities (`l1`, `l2`); otherwise on `main`.
  * Commands: `device.relay` on a switch, light or input_boolean becomes `<domain>.turn_on/off`.
    Acked ok when Home Assistant reports the new state, `unreachable` if it has not in
    COMMAND_TIMEOUT_S, `device_error` if HA refused the call, `not_writable` / `out_of_range`
    at once. `device.name` renames the device in Home Assistant itself.
  * A person switching a relay in Home Assistant (its app, dashboard or voice: a change that
    carries a user) is published as a HOLD, like a phone command through the Matter bridge:
    retained on `<point>/hold` as {v, by: "home-assistant:<user>", until, prio: 90}, so the
    planner works round it for `hold_minutes` (60). A wall switch or an automation carries no
    user and is only a reading.

    python adapters/home_assistant_bridge.py home_assistant.yaml
    python adapters/home_assistant_bridge.py --addon /data/options.json      # inside the add-on

Config (YAML):

    hub: { api: https://iot.microscale.net/api, key_file: /etc/microscale/hub.key }
    broker: { url: wss://iot.microscale.net/mqtt }
    home_assistant: { url: ws://homeassistant.local:8123/api/websocket, token: <long-lived token> }
    label: Microscale
    hold_minutes: 60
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

TABLE_FILE = ROOT / "schema" / "ha-classes.yaml"
COMMAND_TIMEOUT_S = 10.0
HOLD_PRIO = 90
ADAPTER = "home_assistant_bridge@0.1"
SERVICE_DOMAINS = ("switch", "light", "input_boolean")


# ---- the class -> metric table ----
def _f_to_c(v: float) -> float:
    return (v - 32.0) * 5.0 / 9.0


def _k_to_c(v: float) -> float:
    return v - 273.15


CONVERSIONS: dict[str, Callable[[float], float]] = {"f_to_c": _f_to_c, "k_to_c": _k_to_c}


def load_table(path: Path = TABLE_FILE) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())


@dataclass(frozen=True)
class Mapping:
    metric: str
    convert: Callable[[str], Any]       # HA state string -> canonical value (raises ValueError)
    writable: bool = False


def mapping_for(table: dict[str, Any], entity_id: str, attrs: dict[str, Any]) -> Mapping | str:
    """How an entity maps, or why it doesn't (a string, for the log)."""
    domain = entity_id.split(".", 1)[0]
    row = table.get(domain)
    if row is None:
        return f"domain {domain} is not sent"
    if "metric" in row:                                        # switch, light, input_boolean
        return Mapping(row["metric"], lambda s: {"on": "on", "off": "off"}[s], bool(row.get("writable")))
    dc = attrs.get("device_class")
    cls = row.get(dc) if dc else None
    if cls is None:
        return f"{domain} device class {dc or '(none)'} is not in the table"
    if domain == "binary_sensor":
        on, off = cls["on"], cls["off"]
        return Mapping(cls["metric"], lambda s: {"on": on, "off": off}[s])
    unit = attrs.get("unit_of_measurement") or ""
    units = cls.get("units") or {}
    if unit not in units:
        return f"{domain}.{dc} in {unit or '(no unit)'} is not in the table"
    conv = units[unit]
    fn = CONVERSIONS[conv] if isinstance(conv, str) else (lambda v, k=float(conv): v * k)
    return Mapping(cls["metric"], lambda s: round(fn(float(s)), 6))


# ---- Home Assistant's WebSocket API ----
class HaError(RuntimeError):
    pass


class HaConnection:
    """Home Assistant's WebSocket API: auth, numbered requests, and a stream of events."""

    def __init__(self, url: str, token: str, on_event: Callable[[dict], None],
                 on_close: Callable[[], None] | None = None):
        self.url, self._token = url, token
        self._on_event, self._on_close = on_event, on_close
        self._ws = None
        self._next = 1
        self._waiting: dict[int, Future] = {}
        self._lock = threading.Lock()
        self.version: str | None = None

    def connect(self) -> None:
        from websockets.sync.client import connect
        self._ws = connect(self.url, max_size=None, open_timeout=15)
        hello = json.loads(self._ws.recv(timeout=15))
        if hello.get("type") != "auth_required":
            raise HaError(f"Home Assistant said {hello.get('type')!r}, expected auth_required")
        self._ws.send(json.dumps({"type": "auth", "access_token": self._token}))
        reply = json.loads(self._ws.recv(timeout=15))
        if reply.get("type") != "auth_ok":
            raise HaError(f"Home Assistant refused the token: {reply.get('message') or reply.get('type')}")
        self.version = reply.get("ha_version")
        threading.Thread(target=self._read, daemon=True, name="ha-ws").start()

    def _read(self) -> None:
        try:
            for raw in self._ws:
                msg = json.loads(raw)
                if msg.get("type") == "result":
                    fut = self._waiting.pop(msg.get("id"), None)
                    if fut is not None:
                        if msg.get("success"):
                            fut.set_result(msg.get("result"))
                        else:
                            fut.set_exception(HaError((msg.get("error") or {}).get("message") or "failed"))
                elif msg.get("type") == "event":
                    try:
                        self._on_event(msg.get("event") or {})
                    except Exception as e:  # noqa: BLE001 — one bad event must not kill the reader
                        print(f"home assistant: event handler failed: {e!r}")
        except Exception as e:  # noqa: BLE001 — closed: the bridge reconnects
            print(f"home assistant: connection closed ({e!r})")
        for fut in list(self._waiting.values()):
            if not fut.done():
                fut.set_exception(HaError("connection closed"))
        self._waiting.clear()
        if self._on_close:
            self._on_close()

    def request(self, type_: str, timeout: float = 15.0, **body: Any) -> Any:
        """Send one request and wait for its result. Never call from an event handler."""
        with self._lock:
            mid = self._next
            self._next += 1
            fut: Future = Future()
            self._waiting[mid] = fut
            self._ws.send(json.dumps({"id": mid, "type": type_, **body}))
        return fut.result(timeout=timeout)

    def close(self) -> None:
        if self._ws is not None:
            self._ws.close()


# ---- what the bridge keeps per child ----
@dataclass
class Point:
    entity_id: str
    channel: str
    mapping: Mapping


@dataclass
class Child:
    child: str
    address: str                      # HA's device id, or a hash of a device-less entity's id
    device_id: str | None             # None: one entity standing alone
    name: str | None
    model: str
    points: dict[str, Point] = field(default_factory=dict)       # entity_id -> point
    online: bool | None = None

    def channels(self) -> list[dict[str, Any]]:
        by: dict[str, set[str]] = {}
        for p in self.points.values():
            by.setdefault(p.channel, set()).add(p.mapping.metric)
        order = sorted(by, key=lambda c: (c != "main", c))
        return [{"id": c, "points": sorted(by[c])} for c in order]


def child_for_address(address: str) -> str:
    return "ha-" + re.sub(r"[^0-9a-f]", "", address.lower())[-6:]       # historian/provision.child_id


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "_", s.lower()).strip("_")


def assign_channels(entities: list[tuple[str, Mapping]]) -> dict[str, str]:
    """entity_id -> channel. A metric the device has once goes on main; a metric it has more
    than once gives each of its entities a channel named after what sets them apart."""
    by_metric: dict[str, list[str]] = {}
    for eid, m in sorted(entities):
        by_metric.setdefault(m.metric, []).append(eid)
    out: dict[str, str] = {}
    for metric, eids in by_metric.items():
        if len(eids) == 1:
            out[eids[0]] = "main"
            continue
        objs = [e.split(".", 1)[1] for e in eids]
        prefix = os.path.commonprefix(objs)
        prefix = prefix[: prefix.rfind("_") + 1] if "_" in prefix else ""
        taken: set[str] = set()
        for i, (eid, obj) in enumerate(zip(eids, objs), start=1):
            ch = _slug(obj[len(prefix):]) or f"ch{i}"
            if ch == "main" or ch in taken:
                ch = f"{ch}_{i}"
            taken.add(ch)
            out[eid] = ch
    return out


class HomeAssistantBridge:
    def __init__(self, cfg: dict[str, Any], *, http=None,  # noqa: ANN001 — tests inject
                 clock: Callable[[], float] = time.time):
        self._clock = clock
        self._lock = threading.RLock()
        self.table = load_table()
        hub = cfg.get("hub") or {}
        key = hub.get("key") or os.environ.get("HUB_KEY") or (
            Path(hub["key_file"]).read_text() if hub.get("key_file") else "")
        if not key.strip():
            raise SystemExit("the Home Assistant bridge needs a hub key: hub.key, hub.key_file or HUB_KEY")
        self.hub = HubSession(hub["api"], key, http=http)
        self.hub.login()
        self.site, self.hub_id = self.hub.site, self.hub.hub
        self.label = str(cfg.get("label") or "Microscale")
        self.hold_minutes = float(cfg.get("hold_minutes", 60))

        ha = cfg.get("home_assistant") or {}
        self._ha_url = ha.get("url") or "ws://supervisor/core/websocket"
        self._ha_token = ha.get("token") or os.environ.get("SUPERVISOR_TOKEN") or ""
        if not self._ha_token:
            raise SystemExit("no Home Assistant token: home_assistant.token, or run as the add-on")
        self.ha: HaConnection | None = None

        b = cfg.get("broker") or {}
        self._broker = connect_kwargs(b.get("url"), b.get("host", "localhost"), int(b.get("port", 1883)))
        self._client = make_client(f"{self.site}.{self.hub_id}.ha", self._broker,
                                   username=self.hub.username, password=self.hub.token)
        self.hub.token_changed()
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message

        self.children: dict[str, Child] = {}           # child id -> Child
        self._by_entity: dict[str, Child] = {}
        self._states: dict[str, dict] = {}             # entity_id -> HA state object
        self._users: dict[str, str] = {}               # HA user id -> name
        self._me: str | None = None                    # the user this bridge's own calls carry
        self._announced: set[str] = set()
        self._ours: dict[str, list] = {}               # context id of our call -> [child, point, value, cmd id, deadline]
        self._mseq: dict[tuple[str, str, str], int] = {}
        self._resync = threading.Event()
        self._ha_down = threading.Event()
        self.skipped: dict[str, str] = {}              # labelled entity -> why it is not sent

    # ---- run ----
    def start(self) -> None:
        self._client.connect(self._broker.host, self._broker.port, keepalive=30)
        self._client.loop_start()
        self._connect_ha()
        print(f"home assistant bridge: site={self.site} hub={self.hub_id} ha={self.ha.version} "
              f"label={self.label!r} children={sorted(self.children)}")

    def run(self) -> None:
        self.start()
        while True:
            self.tick()
            time.sleep(1.0)

    def _connect_ha(self) -> None:
        self._ha_down.clear()
        self.ha = HaConnection(self._ha_url, self._ha_token, self._on_event, self._ha_down.set)
        self.ha.connect()
        # events first, so nothing changes unseen between the snapshot and the stream
        self.ha.request("subscribe_events", event_type="state_changed")
        for ev in ("entity_registry_updated", "device_registry_updated", "label_registry_updated"):
            self.ha.request("subscribe_events", event_type=ev)
        try:
            self._me = (self.ha.request("auth/current_user") or {}).get("id")
        except HaError:
            self._me = None
        try:
            self._users = {u["id"]: u.get("name") or u.get("username") or "user"
                           for u in self.ha.request("config/auth/list")}
        except HaError:
            self._users = {}                           # not an admin token: holds say "home-assistant"
        self.sync()

    def tick(self) -> None:
        if self._ha_down.is_set():
            try:
                self._connect_ha()
            except Exception as e:  # noqa: BLE001 — HA restarting: try again next tick
                print(f"home assistant: reconnect failed ({e})")
        if self._resync.is_set():
            self._resync.clear()
            try:
                self.sync()
            except Exception as e:  # noqa: BLE001
                print(f"home assistant: re-reading the registries failed ({e})")
                self._resync.set()
        self.hub.renew()
        with self._lock:
            pending = [c for c in self.children.values() if not self.hub.covers(c.child)]
        for c in pending:
            try:
                self.hub.register("ha", c.address, child=c.child, model=c.model, name=c.name)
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

    # ---- which entities, as which children ----
    def sync(self) -> None:
        """Read the registries and states; rebuild the children from the labels."""
        ha = self.ha
        labels = ha.request("config/label_registry/list")
        devices = {d["id"]: d for d in ha.request("config/device_registry/list")}
        entities = ha.request("config/entity_registry/list")
        states = {s["entity_id"]: s for s in ha.request("get_states")}
        want = {lb["label_id"] for lb in labels
                if str(lb.get("name", "")).casefold() == self.label.casefold()
                or lb.get("label_id") == self.label.casefold()}

        chosen: dict[str | None, list[dict]] = {}
        for e in entities:
            if e.get("disabled_by") or e.get("entity_category") == "config":
                continue
            dev = devices.get(e.get("device_id") or "")
            if want & set(e.get("labels") or []) or (dev and want & set(dev.get("labels") or [])):
                chosen.setdefault(e.get("device_id") if dev else None, []).append(e)

        skipped: dict[str, str] = {}
        built: dict[str, Child] = {}
        for device_id, ents in chosen.items():
            groups = [ents] if device_id else [[e] for e in ents]      # a device-less entity stands alone
            for group in groups:
                mapped: list[tuple[str, Mapping]] = []
                for e in group:
                    st = states.get(e["entity_id"])
                    m = mapping_for(self.table, e["entity_id"], (st or {}).get("attributes") or {})
                    if isinstance(m, str):
                        skipped[e["entity_id"]] = m
                    else:
                        mapped.append((e["entity_id"], m))
                if not mapped:
                    continue
                if device_id:
                    dev = devices[device_id]
                    address = device_id
                    name = dev.get("name_by_user") or dev.get("name")
                    model = " ".join(x for x in (dev.get("manufacturer"), dev.get("model")) if x) or "home-assistant"
                else:
                    e = group[0]
                    address = hashlib.sha1(e["entity_id"].encode()).hexdigest()
                    name = e.get("name") or e.get("original_name") or \
                        ((states.get(e["entity_id"]) or {}).get("attributes") or {}).get("friendly_name")
                    model = f"home-assistant {e['entity_id'].split('.', 1)[0]}"
                cid = child_for_address(address)
                if cid in built:                          # two HA ids ending alike: keep the first
                    print(f"home assistant: {address} would be {cid} too; left out")
                    continue
                chans = assign_channels(mapped)
                c = Child(cid, address, device_id, name, model,
                          {eid: Point(eid, chans[eid], m) for eid, m in mapped})
                built[cid] = c

        with self._lock:
            old = self.children
            for cid, c in built.items():
                prev = old.get(cid)
                if prev is not None:
                    c.online = prev.online
                    if (prev.name, prev.channels()) != (c.name, c.channels()):
                        self._announced.discard(cid)      # re-publish $meta (renamed, entity added)
                        if prev.name != c.name and self.hub.covers(cid):
                            try:
                                self.hub.register("ha", c.address, child=cid, name=c.name)
                            except Exception as e:  # noqa: BLE001
                                print(f"hub: could not save the name of {cid}: {e}")
            for cid in set(old) - set(built):
                # unlabelled: stop sending it; its key on the hub stays until the customer removes it
                self._client.publish(f"ms/{self.site}/{cid}/$online", "false", qos=1, retain=True)
                self._client.unsubscribe(f"ms/{self.site}/{cid}/+/+/cmd")
                self._announced.discard(cid)
            self.children = built
            self._by_entity = {eid: c for c in built.values() for eid in c.points}
            self._states = states
        for eid, why in skipped.items():
            if self.skipped.get(eid) != why:
                print(f"home assistant: {eid} is labelled but not sent: {why}")
        self.skipped = skipped

    # ---- canonical side ----
    def _base(self, c: Child) -> str:
        return f"ms/{self.site}/{c.child}"

    def _descriptor(self, c: Child) -> dict[str, Any]:
        desc = {"schema_version": schema.SCHEMA_VERSION, "device_id": c.child, "site": self.site,
                "model": c.model, "adapter": ADAPTER, "online": c.online is not False, "name": c.name,
                "via": self.hub_id, "radio": "ha", "address": c.address, "channels": c.channels()}
        return {k: v for k, v in desc.items() if v is not None}

    def _announce(self, c: Child) -> None:
        self._client.publish(f"{self._base(c)}/$meta", json.dumps(self._descriptor(c)), qos=1, retain=True)
        self._client.subscribe(f"{self._base(c)}/+/+/cmd", qos=1)
        self._announced.add(c.child)
        self._publish_all(c)

    def _publish_all(self, c: Child) -> None:
        for eid in list(c.points):
            st = self._states.get(eid)
            if st:
                self._publish_state(c, c.points[eid], st)
        self._update_online(c)

    def _on_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        with self._lock:
            ready = [c for c in self.children.values() if self.hub.covers(c.child)]
            self._announced.clear()
        for c in ready:
            self._announce(c)

    def _publish(self, c: Child, channel: str, metric: str, value: Any, *, t_ms: int | None = None,
                 cid: str | None = None) -> None:
        key = (c.child, channel, metric)
        self._mseq[key] = self._mseq.get(key, 0) + 1
        env = schema.build_envelope(metric, value, seq=self._mseq[key], cid=cid, t_ms=t_ms)
        self._client.publish(f"{self._base(c)}/{channel}/{metric}", json.dumps(env), qos=1, retain=True)

    def _publish_state(self, c: Child, p: Point, st: dict, *, cid: str | None = None) -> None:
        s = st.get("state")
        if s in (None, "unavailable", "unknown"):
            return
        try:
            value = p.mapping.convert(s)
        except (ValueError, KeyError, TypeError):
            print(f"home assistant: {p.entity_id} state {s!r} is not a {p.mapping.metric}")
            return
        self._publish(c, p.channel, p.mapping.metric, value, t_ms=_ha_time_ms(st), cid=cid)

    def _update_online(self, c: Child) -> None:
        avail = [self._states.get(eid, {}).get("state") != "unavailable" for eid in c.points]
        online = any(avail)
        if online != c.online:
            c.online = online
            self._client.publish(f"{self._base(c)}/$online", "true" if online else "false", qos=1, retain=True)

    # ---- Home Assistant events (reader thread: never wait on HA here) ----
    def _on_event(self, ev: dict) -> None:
        kind = ev.get("event_type")
        if kind in ("entity_registry_updated", "device_registry_updated", "label_registry_updated"):
            self._resync.set()
            return
        if kind != "state_changed":
            return
        data = ev.get("data") or {}
        eid, new = data.get("entity_id"), data.get("new_state")
        if not eid or new is None:
            return
        with self._lock:
            self._states[eid] = new
            c = self._by_entity.get(eid)
        if c is None or not self.hub.covers(c.child) or c.child not in self._announced:
            return
        p = c.points[eid]
        ctx = new.get("context") or {}
        old_s = (data.get("old_state") or {}).get("state")
        if not self._finish(ctx.get("id") or "", new):
            self._publish_state(c, p, new)
            user = ctx.get("user_id")
            # a person's change (not this bridge's own call, which carries its own user)
            if p.mapping.writable and user and user != self._me and new.get("state") in ("on", "off") \
                    and new.get("state") != old_s:
                self._hold(c, p, new["state"], user)
        self._update_online(c)

    def _hold(self, c: Child, p: Point, state: str, user_id: str) -> None:
        user = self._users.get(user_id)
        hold = {"v": state, "by": f"home-assistant:{user}" if user else "home-assistant",
                "until": int(self._clock() * 1000 + self.hold_minutes * 60_000), "prio": HOLD_PRIO}
        self._client.publish(f"{self._base(c)}/{p.channel}/{p.mapping.metric}/hold", json.dumps(hold),
                             qos=1, retain=True)

    # ---- commands ----
    def _on_message(self, client, userdata, msg):  # noqa: ANN001
        parts = msg.topic.split("/")
        if len(parts) != 6 or parts[0] != "ms" or parts[5] != "cmd":
            return
        with self._lock:
            c = self.children.get(parts[2])
        if c is None:
            return
        channel, metric = parts[3], parts[4]
        try:
            payload = json.loads(msg.payload)
        except ValueError:
            payload = msg.payload.decode(errors="replace").strip()
        # HA calls wait for HA's answer: off the MQTT thread, so acks and readings keep flowing
        threading.Thread(target=self._command, args=(c, channel, metric, payload), daemon=True).start()

    def _ack(self, c: Child, channel: str, metric: str, cid: str | None, ok: bool, err: str | None = None) -> None:
        if cid:
            self._client.publish(f"{self._base(c)}/{channel}/{metric}/ack",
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
        p = next((p for p in c.points.values() if p.channel == channel and p.mapping.metric == metric), None)
        if p is None or not p.mapping.writable:
            self._ack(c, channel, metric, cid, False, "not_writable")
            return
        try:
            schema._check_commanded_value(metric, value)
        except schema.SchemaError:
            self._ack(c, channel, metric, cid, False, "out_of_range")
            return
        domain = p.entity_id.split(".", 1)[0]
        if domain not in SERVICE_DOMAINS:
            self._ack(c, channel, metric, cid, False, "not_writable")
            return
        if (self._states.get(p.entity_id) or {}).get("state") == value:
            self._publish(c, channel, metric, value, cid=cid)
            self._ack(c, channel, metric, cid, True)
            return
        try:
            res = self.ha.request("call_service", domain=domain, service=f"turn_{value}",
                                  target={"entity_id": p.entity_id}, return_response=False)
        except Exception as e:  # noqa: BLE001 — HA refused the call or is gone
            print(f"home assistant: {p.entity_id} turn_{value} failed: {e}")
            self._ack(c, channel, metric, cid, False, "device_error")
            return
        ctx = ((res or {}).get("context") or {}).get("id")
        with self._lock:
            if (self._states.get(p.entity_id) or {}).get("state") == value:
                done = True                          # the state change beat the call's result
            else:
                done = False
                if ctx:
                    self._ours[ctx] = [c, p, value, cid, self._clock() + COMMAND_TIMEOUT_S]
        if done or not ctx:
            if done:
                self._publish(c, channel, metric, value, cid=cid)
                self._ack(c, channel, metric, cid, True)
            else:
                self._ack(c, channel, metric, cid, False, "device_error")

    def _finish(self, ctx_id: str, new: dict) -> bool:
        """The state our call asked for has arrived: publish it with the command's id and ack."""
        with self._lock:
            row = self._ours.get(ctx_id)
            if row is None or new.get("state") != row[2]:
                return False                          # not ours, or an in-between state
            del self._ours[ctx_id]
        c, p, _value, cid, _ = row
        self._publish_state(c, p, new, cid=cid)
        self._ack(c, p.channel, p.mapping.metric, cid, True)
        return True

    def _expire_commands(self) -> None:
        now = self._clock()
        with self._lock:
            late = [(k, r) for k, r in self._ours.items() if r[4] <= now]
            for k, _ in late:
                del self._ours[k]
        for _, (c, p, _v, cid, _d) in late:
            self._ack(c, p.channel, p.mapping.metric, cid, False, "unreachable")

    def _rename(self, c: Child, payload: Any) -> None:
        value = payload.get("v") if isinstance(payload, dict) else payload
        name = " ".join(str(value or "").split())
        if not 0 < len(name) <= 40 or any(ch in name for ch in "/+#"):
            return
        try:
            if c.device_id:
                self.ha.request("config/device_registry/update", device_id=c.device_id, name_by_user=name)
            else:
                self.ha.request("config/entity_registry/update", entity_id=next(iter(c.points)), name=name)
        except Exception as e:  # noqa: BLE001
            print(f"home assistant: could not rename {c.child}: {e}")
            return
        # HA announces the registry change; the re-sync republishes $meta and saves the name
        self._resync.set()


def _ha_time_ms(st: dict) -> int | None:
    from datetime import datetime
    ts = st.get("last_updated") or st.get("last_changed")
    if not ts:
        return None
    try:
        return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def config_from_addon(options: dict[str, Any]) -> dict[str, Any]:
    """The add-on's options (/data/options.json) as a bridge config. Inside the add-on Home
    Assistant is ws://supervisor/core/websocket and the token is SUPERVISOR_TOKEN."""
    return {
        "hub": {"api": options.get("api") or "https://iot.microscale.net/api", "key": options.get("hub_key") or ""},
        "broker": {"url": options.get("broker") or "wss://iot.microscale.net/mqtt"},
        "home_assistant": {"url": "ws://supervisor/core/websocket", "token": os.environ.get("SUPERVISOR_TOKEN", "")},
        "label": options.get("label") or "Microscale",
        "hold_minutes": options.get("hold_minutes", 60),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Microscale Home Assistant bridge")
    ap.add_argument("config", type=Path, nargs="?")
    ap.add_argument("--addon", type=Path, help="the add-on's options.json")
    args = ap.parse_args()
    if args.addon:
        cfg = config_from_addon(json.loads(args.addon.read_text()))
    elif args.config:
        cfg = yaml.safe_load(args.config.read_text())
    else:
        ap.error("give a config file, or --addon /data/options.json")
    while True:
        try:
            HomeAssistantBridge(cfg).run()
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001 — HA or the API not up yet (the add-on starts early)
            print(f"home assistant bridge: {e!r}; starting again in 30 s")
            time.sleep(30)


if __name__ == "__main__":
    main()
