"""ChirpStack bridge (docs/lorawan.md, docs/radios.md §5b): LoRaWAN devices -> canonical topics.

Shop-bought LoRaWAN sensors (tank gauges, soil probes, door contacts, GPS trackers, relays) reach
the site through an 8-channel gateway (SX1302) and the ChirpStack v4 network server, which keeps
each device's keys, lets it join, drops the copies of a message heard by several gateways,
decrypts it and decodes it with the device profile's codec. ChirpStack publishes every event on
MQTT (its MQTT integration, JSON marshaler):

    application/<application id>/device/<DevEUI>/event/up       a decoded uplink (`object`)
    application/<application id>/device/<DevEUI>/event/join     the device joined
    application/<application id>/device/<DevEUI>/event/status   battery level and link margin

This bridge, on the hub's key like the Zigbee and LoRa bridges:

  * makes each LoRaWAN device one child of the hub, `lw-<last 6 hex of its DevEUI>`
    (iotcore.hub.child_id("lorawan", DevEUI)), registered when it joins or first sends;
  * maps the decoded `object` to canonical metrics through schema/lorawan-profiles.yaml, a row
    per device family, found by the device's ChirpStack device profile name (or a tag, or its row
    here). Fields the row does not name are never guessed at: they are logged once per device as
    unmapped. A device with no row still reports its signal and battery;
  * publishes device.rssi and device.snr from the best gateway that heard each uplink,
    device.battery from status events (or from the payload, when the row maps it), each reading
    stamped with the uplink's own time;
  * drops an uplink it has had already (the same deduplication id, or a frame counter it has
    passed without a newer time: an MQTT redelivery, a restarted ChirpStack replaying), keeping
    the counters across restarts in `state_file`;
  * takes commands only for the points the row declares writable (a relay, a valve), queues the
    downlink on ChirpStack's MQTT topic (application/<app>/device/<DevEUI>/command/down, with the
    row's fPort and bytes) and acks it when the device's next uplink reports the new state, or
    `unreachable` after `command_timeout_s` (a class A device hears a downlink only after it sends).

    python adapters/chirpstack_bridge.py chirpstack_bridge.yaml            # run
    python adapters/chirpstack_bridge.py chirpstack_bridge.yaml add-device --label "LW:D0:..." \\
        --profile dragino.lht65n --name "Cold room" --app-key-file /tmp/key   # AppKey never logged
    python adapters/chirpstack_bridge.py chirpstack_bridge.yaml add-gateway --gateway-id <EUI>
    python adapters/chirpstack_bridge.py chirpstack_bridge.yaml profiles   # the table's rows

Config:

    hub: { api: http://127.0.0.1:8091, key_file: /config/secrets/local.key }
    broker: { url: mqtt://127.0.0.1:1883 }             # canonical side (the hub's broker)
    chirpstack:
      mqtt: { url: mqtt://127.0.0.1:1883, username: hub, password_file: ... }   # omit: same as broker
      topic_prefix: application                       # ChirpStack's integration topic prefix
      applications: ["+"]                             # or the application ids this hub reads
      api: { url: http://127.0.0.1:8090, token_file: /config/secrets/chirpstack.token,
             tenant_id: ..., application_id: ... }    # REST (chirpstack-rest-api): add-device only
    state_file: /data/lorawan-state.json
    command_timeout_s: 1800
    devices:                                          # optional rows, by DevEUI
      a840414ec1b2c3d4: { profile: dragino.ldds75, child: tank-1, tank: { empty_m: 2.10, full_m: 0.30 } }

With ChirpStack on the cloud VM instead of the hub (docs/lorawan.md), `chirpstack.mqtt` points at
that server's MQTT and `applications` names the site's own application.
"""
from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "sdk"))

import yaml  # noqa: E402

from iotcore import schema  # noqa: E402
from iotcore.broker import connect_kwargs, make_client  # noqa: E402
from iotcore.hub import HubSession, child_id as hub_child_id  # noqa: E402

TABLE_FILE = ROOT / "schema" / "lorawan-profiles.yaml"
ADAPTER = "chirpstack_bridge@0.1"
RADIO = "lorawan"
COMMAND_TIMEOUT_S = 1800.0          # a class A device hears its downlink after its next uplink
SAVE_EVERY_S = 30.0
DEDUP_KEEP = 256                    # deduplication ids remembered per device
SIGNAL = ("device.rssi", "device.snr")
EUI_RE = re.compile(r"^[0-9a-f]{16}$")
KEY_RE = re.compile(r"^[0-9a-f]{32}$")
NAME_OK = re.compile(r"^[\w][\w .,'()&-]{0,39}$")
NUMBER_RE = re.compile(r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)")


def child_id(dev_eui: str) -> str:
    """The provisioning API's own id for a LoRaWAN child: lw-<last 6 hex of the DevEUI>."""
    return hub_child_id(RADIO, dev_eui)


def norm_eui(value: Any) -> str | None:
    """A DevEUI / JoinEUI / gateway id as 16 lower-case hex digits, or None."""
    s = re.sub(r"[^0-9a-fA-F]", "", str(value or "")).lower()
    return s if EUI_RE.match(s) else None


# ── the table ─────────────────────────────────────────────────────────────────


@dataclass
class Field:
    path: str
    metric: str
    channel: str = "main"
    scale: float | None = None
    values: dict[str, Any] | None = None
    invalid: list[float] = field(default_factory=list)

    def convert(self, raw: Any) -> Any:
        """The canonical value of one decoded field, or None (no reading, or not one we can read)."""
        if raw is None:
            return None
        if self.values is not None:
            return self.values.get(_key(raw))
        unit = schema.canonical_unit(self.metric)
        if unit == "bool":
            if isinstance(raw, bool):
                return raw
            return {"1": True, "true": True, "0": False, "false": False}.get(_key(raw))
        n = to_number(raw)
        if n is None or any(abs(n - bad) < 1e-9 for bad in self.invalid):
            return None
        return round(n * self.scale, 6) if self.scale is not None else n


@dataclass
class Writable:
    channel: str
    metric: str
    fport: int
    encode: dict[str, bytes]
    confirmed: bool = False


@dataclass
class Profile:
    key: str
    model: str
    family: str = ""
    match: list[str] = field(default_factory=list)
    fields: list[Field] = field(default_factory=list)
    ignore: set[str] = field(default_factory=set)
    writable: dict[tuple[str, str], Writable] = field(default_factory=dict)

    def points(self) -> set[tuple[str, str]]:
        return {(f.channel, f.metric) for f in self.fields} | set(self.writable)


def _key(v: Any) -> str:
    """A decoded value as a lookup key: 1, 1.0, "1" -> "1"; True -> "true"; "OPEN" -> "open"."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip().lower()


def to_number(v: Any) -> float | None:
    """A number, or a number written as text with or without its unit ("1752 mm", "25.60")."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = NUMBER_RE.match(v)
        if m:
            return float(m.group(1))
    return None


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def load_profiles(path: Path = TABLE_FILE) -> dict[str, Profile]:
    doc = yaml.safe_load(path.read_text()) or {}
    out: dict[str, Profile] = {}
    for key, row in (doc.get("profiles") or {}).items():
        fields = []
        for p, spec in (row.get("fields") or {}).items():
            metric = spec["metric"]
            if not schema.is_metric(metric):
                raise schema.SchemaError(f"lorawan-profiles {key}.{p}: unknown metric {metric}")
            values = spec.get("values")
            fields.append(Field(p, metric, spec.get("channel", "main"), spec.get("scale"),
                                {_key(k): v for k, v in values.items()} if values else None,
                                [float(x) for x in spec.get("invalid") or []]))
        writable = {}
        for point, w in (row.get("writable") or {}).items():
            channel, _, metric = point.partition("/")
            if not schema.is_writable(metric):
                raise schema.SchemaError(f"lorawan-profiles {key}: {metric} is not writable")
            writable[(channel, metric)] = Writable(
                channel, metric, int(w["fport"]),
                {_key(k): bytes.fromhex(v) for k, v in (w.get("encode") or {}).items()},
                bool(w.get("confirmed", False)))
        out[key] = Profile(key, row.get("model") or key, row.get("family", ""),
                           [_squash(m) for m in row.get("match") or []], fields,
                           set(row.get("ignore") or []), writable)
    return out


def profile_for_name(table: dict[str, Profile], name: str | None) -> Profile | None:
    """The row a ChirpStack device profile name picks: the longest match word found in it."""
    s = _squash(name or "")
    best, best_len = None, 0
    for p in table.values():
        for word in p.match:
            if word and word in s and len(word) > best_len:
                best, best_len = p, len(word)
    return best


def lookup(obj: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(obj, dict) or part not in obj:
            return None
        obj = obj[part]
    return obj


def leaf_paths(obj: Any, prefix: str = "") -> set[str]:
    if not isinstance(obj, dict):
        return {prefix} if prefix else set()
    out: set[str] = set()
    for k, v in obj.items():
        p = f"{prefix}.{k}" if prefix else str(k)
        out |= leaf_paths(v, p) if isinstance(v, dict) and v else {p}
    return out


def decode(profile: Profile | None, obj: Any) -> tuple[list[tuple[str, str, Any]], set[str]]:
    """(channel, metric, value) for every field the row maps, and the fields it does not know."""
    if not isinstance(obj, dict):
        return [], set()
    if profile is None:
        return [], leaf_paths(obj)
    readings = []
    for f in profile.fields:
        v = f.convert(lookup(obj, f.path))
        if v is not None:
            readings.append((f.channel, f.metric, v))
    known = {f.path for f in profile.fields} | profile.ignore
    unmapped = {p for p in leaf_paths(obj)
                if p not in known and not any(p.startswith(k + ".") for k in known)}
    return readings, unmapped


def best_gateway(rx_info: Any) -> dict | None:
    """The gateway that heard an uplink best: highest SNR, then RSSI."""
    rows = [r for r in rx_info or [] if isinstance(r, dict) and isinstance(r.get("rssi"), (int, float))]
    if not rows:
        return None
    return max(rows, key=lambda r: (float(r.get("snr", -99.0)), float(r["rssi"])))


def event_ms(stamp: Any, now: float) -> int:
    """ChirpStack's event time (RFC 3339, nanoseconds, Z or an offset) in epoch ms."""
    if isinstance(stamp, str):
        m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$", stamp.strip())
        if m:
            base, frac, tz = m.groups()
            tz = "+00:00" if tz in (None, "Z") else (tz if ":" in tz else tz[:3] + ":" + tz[3:])
            try:
                dt = datetime.fromisoformat(f"{base}.{(frac or '0')[:6].ljust(6, '0')}{tz}")
                return int(dt.astimezone(timezone.utc).timestamp() * 1000)
            except ValueError:
                pass
    return int(now * 1000)


# ── devices ───────────────────────────────────────────────────────────────────


@dataclass
class Device:
    dev_eui: str
    child: str
    app: str
    profile: Profile | None = None
    profile_name: str | None = None
    name: str | None = None
    tank: dict[str, float] | None = None
    fcnt: int = -1
    last_ms: int = 0
    dedup: deque = field(default_factory=lambda: deque(maxlen=DEDUP_KEEP))
    seen: set[tuple[str, str]] = field(default_factory=set)
    unmapped: set[str] = field(default_factory=set)       # already logged
    # (channel, metric) -> [value, cmd id or None, deadline]
    pending: dict[tuple[str, str], list] = field(default_factory=dict)

    @property
    def model(self) -> str:
        if self.profile:
            return self.profile.model
        slug = re.sub(r"[^a-z0-9._-]+", "-", (self.profile_name or "unknown").lower()).strip("-")
        return f"lorawan.{slug or 'unknown'}"


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)


def _secret(cfg: dict, name: str) -> str | None:
    if cfg.get(name):
        return str(cfg[name])
    f = cfg.get(f"{name}_file")
    if f:
        try:
            return Path(f).read_text().strip()
        except FileNotFoundError:
            return None
    return None


class ChirpStackBridge:
    def __init__(self, config_path: Path, *, http=None, table: dict[str, Profile] | None = None,  # noqa: ANN001
                 clock: Callable[[], float] = time.time):
        cfg = yaml.safe_load(config_path.read_text()) or {}
        self._clock = clock
        self._lock = threading.RLock()
        self.table = table if table is not None else load_profiles()
        hub = cfg.get("hub") or {}
        key = hub.get("key") or os.environ.get("HUB_KEY") or (
            Path(hub["key_file"]).read_text() if hub.get("key_file") else "")
        if not key.strip():
            raise SystemExit("the ChirpStack bridge needs a hub key: hub.key, hub.key_file or HUB_KEY")
        self.hub = HubSession(hub["api"], key, http=http)
        self.hub.login()
        self.site, self.hub_id = self.hub.site, self.hub.hub

        cs = cfg.get("chirpstack") or {}
        self.prefix = str(cs.get("topic_prefix", "application")).strip("/")
        self.applications = [str(a) for a in cs.get("applications") or ["+"]]
        self.command_timeout = float(cfg.get("command_timeout_s", COMMAND_TIMEOUT_S))
        self.state_file = config_path.parent / cfg.get("state_file", "lorawan-state.json")
        self.rows: dict[str, dict] = {}
        for eui, row in (cfg.get("devices") or {}).items():
            e = norm_eui(eui)
            if e is None:
                raise SystemExit(f"devices: {eui!r} is not a DevEUI (16 hex digits)")
            if row.get("profile") and row["profile"] not in self.table:
                raise SystemExit(f"devices: {eui}: no profile {row['profile']!r} in lorawan-profiles.yaml")
            self.rows[e] = dict(row)
        self.devices: dict[str, Device] = {}
        self._held: dict[str, dict] = {}            # DevEUI -> latest uplink while not yet covered
        self._announced: set[str] = set()
        self._dirty, self._saved_at = False, 0.0
        self._load_state()

        b = cfg.get("broker") or {}
        self._broker = connect_kwargs(b.get("url"), b.get("host", "localhost"), int(b.get("port", 1883)))
        self._client = make_client(f"{self.site}.{self.hub_id}.lorawan", self._broker,
                                   username=self.hub.username, password=self.hub.token)
        self.hub.token_changed()
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        src = cs.get("mqtt")
        if src:
            self._src_broker = connect_kwargs(src.get("url"), src.get("host", "localhost"),
                                              int(src.get("port", 1883)))
            self._src = make_client(f"{self.site}.{self.hub_id}.chirpstack", self._src_broker,
                                    username=src.get("username"), password=_secret(src, "password"))
            self._src.on_connect = lambda c, u, f, rc: self._subscribe_source(c)
            self._src.on_message = self._on_message
        else:
            self._src_broker, self._src = self._broker, self._client
        self._mseq: dict[tuple[str, str, str], int] = {}

    # ---- state ----
    def _load_state(self) -> None:
        if not self.state_file.exists():
            return
        try:
            st = json.loads(self.state_file.read_text())
        except ValueError:
            print(f"lorawan: {self.state_file} unreadable; frame counters start again")
            return
        for eui, row in (st.get("devices") or {}).items():
            d = self._device(eui, str(row.get("app") or "+"), row.get("profile_name"), row.get("tags") or {},
                             row.get("name"))
            if d:
                d.fcnt, d.last_ms = int(row.get("fcnt", -1)), int(row.get("t", 0))

    def _save_state(self, force: bool = False) -> None:
        now = self._clock()
        if not (self._dirty and (force or now - self._saved_at >= SAVE_EVERY_S)):
            return
        with self._lock:
            st = {"devices": {d.dev_eui: {"app": d.app, "profile_name": d.profile_name, "name": d.name,
                                          "tags": ({"microscale_profile": d.profile.key} if d.profile else {}),
                                          "fcnt": d.fcnt, "t": d.last_ms}
                              for d in self.devices.values()}}
        _write_private(self.state_file, json.dumps(st))
        self._dirty, self._saved_at = False, now

    # ---- which device, which row ----
    def _profile(self, eui: str, profile_name: str | None, tags: dict) -> Profile | None:
        row = self.rows.get(eui) or {}
        if row.get("profile"):
            return self.table[row["profile"]]
        tagged = (tags or {}).get("microscale_profile")
        if tagged in self.table:
            return self.table[tagged]
        return profile_for_name(self.table, profile_name)

    def _device(self, eui: Any, app: str, profile_name: str | None, tags: dict,
                name: str | None) -> Device | None:
        e = norm_eui(eui)
        if e is None:
            return None
        with self._lock:
            d = self.devices.get(e)
            row = self.rows.get(e) or {}
            if d is None:
                d = Device(e, row.get("child") or child_id(e), app)
                d.tank = row.get("tank")
                self.devices[e] = d
            if app != "+":
                d.app = app
            if profile_name:
                d.profile_name = profile_name
            p = self._profile(e, d.profile_name, tags)
            if p is not d.profile:
                d.profile = p
                if e in self._announced:
                    self._announced.discard(e)          # new points: announce again
            if row.get("name") or (name and norm_eui(name) != e):
                d.name = row.get("name") or name
            return d

    def _by_child(self, child: str) -> Device | None:
        with self._lock:
            return next((d for d in self.devices.values() if d.child == child), None)

    # ---- run ----
    def start(self) -> None:
        if self._src is not self._client:
            self._src.connect(self._src_broker.host, self._src_broker.port, keepalive=30)
            self._src.loop_start()
        self._client.connect(self._broker.host, self._broker.port, keepalive=30)
        self._client.loop_start()
        print(f"chirpstack bridge: site={self.site} hub={self.hub_id} "
              f"chirpstack={self._src_broker.host}:{self._src_broker.port} apps={self.applications} "
              f"devices={sorted(d.child for d in self.devices.values())}")

    def run(self) -> None:
        self.start()
        try:
            while True:
                self.tick()
                time.sleep(1.0)
        finally:
            self._save_state(force=True)

    def tick(self) -> None:
        self.hub.renew()
        with self._lock:
            todo = [d for d in self.devices.values() if not self.hub.covers(d.child)]
        for d in todo:
            if d.dev_eui in self.hub.refused:
                continue
            try:
                self.hub.register(RADIO, d.dev_eui, child=d.child, model=d.model, name=d.name)
            except Exception as e:  # noqa: BLE001 — the API down: next tick
                print(f"hub: could not register {d.child}: {e}")
        if self.hub.token_changed():
            # the broker reads the children from the token: reconnect with it (as the Zigbee bridge)
            self._client.loop_stop()
            self._client.username_pw_set(self.hub.username, self.hub.token)
            try:
                self._client.reconnect()
            except OSError as e:
                print(f"hub: reconnect failed ({e}); the network loop keeps trying")
            self._client.loop_start()
        with self._lock:
            fresh = [d for d in self.devices.values()
                     if self.hub.covers(d.child) and d.dev_eui not in self._announced]
        for d in fresh:
            self._announce(d)
        with self._lock:
            held = [(e, ev) for e, ev in self._held.items() if self.hub.covers(self.devices[e].child)]
            for e, _ in held:
                del self._held[e]
        for e, ev in held:
            self._uplink(self.devices[e], ev)
        self._expire_commands()
        self._save_state()

    # ---- canonical side ----
    def _base(self, d: Device) -> str:
        return f"ms/{self.site}/{d.child}"

    def _descriptor(self, d: Device) -> dict[str, Any]:
        pts = set(d.seen) | {("main", m) for m in SIGNAL}
        if d.profile:
            pts |= set(d.profile.writable)
        by: dict[str, set[str]] = {}
        for ch, m in pts:
            by.setdefault(ch, set()).add(m)
        chans = [{"id": c, "points": sorted(by[c])} for c in sorted(by, key=lambda c: (c != "main", c))]
        desc = {"schema_version": schema.SCHEMA_VERSION, "device_id": d.child, "site": self.site,
                "model": d.model, "adapter": ADAPTER, "online": True, "name": d.name,
                "via": self.hub_id, "radio": RADIO, "address": d.dev_eui, "channels": chans}
        return {k: v for k, v in desc.items() if v is not None}

    def _announce(self, d: Device) -> None:
        self._client.publish(f"{self._base(d)}/$meta", json.dumps(self._descriptor(d)), qos=1, retain=True)
        # every command for the device, so one it cannot take is refused with an ack, not ignored
        self._client.subscribe(f"{self._base(d)}/+/+/cmd", qos=1)
        with self._lock:
            self._announced.add(d.dev_eui)

    def _subscribe_source(self, client) -> None:  # noqa: ANN001
        for app in self.applications:
            client.subscribe(f"{self.prefix}/{app}/device/+/event/+", qos=1)

    def _on_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        with self._lock:
            self._announced.clear()
            devices = [d for d in self.devices.values() if self.hub.covers(d.child)]
        for d in devices:
            self._announce(d)
        if self._src is client:
            self._subscribe_source(client)

    def _publish(self, d: Device, channel: str, metric: str, value: Any, t_ms: int,
                 cid: str | None = None) -> None:
        try:
            schema._check_commanded_value(metric, value)     # the metric's type, enum and range
            env = schema.build_envelope(metric, value, t_ms=t_ms, cid=cid)
        except schema.SchemaError as e:
            print(f"lorawan: {d.child}: {e}; not published")
            return
        if (channel, metric) not in d.seen:
            d.seen.add((channel, metric))
            self._client.publish(f"{self._base(d)}/$meta", json.dumps(self._descriptor(d)), qos=1, retain=True)
        key = (d.child, channel, metric)
        self._mseq[key] = self._mseq.get(key, 0) + 1
        env["seq"] = self._mseq[key]
        self._client.publish(f"{self._base(d)}/{channel}/{metric}", json.dumps(env), qos=1, retain=True)

    # ---- ChirpStack side ----
    def _on_message(self, client, userdata, msg):  # noqa: ANN001
        parts = msg.topic.split("/")
        if parts[0] == "ms":
            if len(parts) == 6 and parts[5] == "cmd":
                self._on_command(parts, msg.payload)
            return
        if len(parts) != 6 or parts[0] != self.prefix or parts[2] != "device" or parts[4] != "event":
            return
        try:
            ev = json.loads(msg.payload)
        except (ValueError, UnicodeDecodeError):
            print(f"lorawan: {msg.topic}: not JSON (is ChirpStack's MQTT integration set to json?); ignored")
            return
        if not isinstance(ev, dict):
            return
        self.on_event(parts[1], parts[3], parts[5], ev)

    def on_event(self, app: str, eui: str, kind: str, ev: dict) -> None:
        info = ev.get("deviceInfo") if isinstance(ev.get("deviceInfo"), dict) else {}
        dev_eui = norm_eui(info.get("devEui") or eui)
        if dev_eui is None or kind not in ("up", "join", "status"):
            return                          # ack, txack, log, location, integration: not readings
        d = self._device(dev_eui, str(info.get("applicationId") or app), info.get("deviceProfileName"),
                         info.get("tags") or {}, info.get("deviceName"))
        if d is None:
            return
        if kind == "join":
            with self._lock:
                d.fcnt, self._dirty = -1, True       # a join starts the frame counter again
            print(f"lorawan: {d.child} ({dev_eui}) joined")
            return
        if not self.hub.covers(d.child):
            if kind == "up":
                with self._lock:
                    self._held[dev_eui] = ev        # published once it is registered
            return
        if kind == "status":
            self._status(d, ev)
        else:
            self._uplink(d, ev)

    def _status(self, d: Device, ev: dict) -> None:
        t = event_ms(ev.get("time"), self._clock())
        if ev.get("batteryLevelUnavailable") or ev.get("externalPowerSource"):
            return
        level = ev.get("batteryLevel")
        if isinstance(level, (int, float)) and not isinstance(level, bool):
            self._publish(d, "main", "device.battery", round(float(level), 1), t)

    def _uplink(self, d: Device, ev: dict) -> None:
        t = event_ms(ev.get("time"), self._clock())
        fcnt = ev.get("fCnt")
        fcnt = int(fcnt) if isinstance(fcnt, (int, float)) and not isinstance(fcnt, bool) else None
        dedup = ev.get("deduplicationId")
        with self._lock:
            if dedup and dedup in d.dedup:
                return
            if fcnt is not None and fcnt <= d.fcnt and t <= d.last_ms:
                print(f"lorawan: {d.child} frame {fcnt} already had (last {d.fcnt}); dropped")
                return
            if fcnt is not None and fcnt < d.fcnt:
                print(f"lorawan: {d.child} frame counter went back ({d.fcnt} -> {fcnt}): rejoined")
            if dedup:
                d.dedup.append(dedup)
            if fcnt is not None:
                d.fcnt = fcnt
            d.last_ms = max(d.last_ms, t)
            self._dirty = True
        obj = ev.get("object")
        readings, unmapped = decode(d.profile, obj)
        if obj is None and ev.get("data") and "no-codec" not in d.unmapped:
            d.unmapped.add("no-codec")
            print(f"lorawan: {d.child} sends no decoded payload: give its device profile "
                  f"({d.profile_name}) the maker's codec in ChirpStack")
        new = unmapped - d.unmapped
        if new:
            d.unmapped |= new
            why = (f"no row in lorawan-profiles.yaml for device profile {d.profile_name!r}" if d.profile is None
                   else f"not in row {d.profile.key}")
            print(f"lorawan: {d.child}: fields not mapped ({why}): {', '.join(sorted(new))}")
        for channel, metric, value in readings:
            self._publish(d, channel, metric, value, t, cid=self._confirm(d, channel, metric, value))
            if metric == "level.distance" and channel == "main" and d.tank:
                frac = self._fraction(d, value)
                if frac is not None:
                    self._publish(d, "main", "level.fraction", frac, t)
        gw = best_gateway(ev.get("rxInfo"))
        if gw:
            self._publish(d, "main", "device.rssi", float(gw["rssi"]), t)
            if isinstance(gw.get("snr"), (int, float)):
                self._publish(d, "main", "device.snr", float(gw["snr"]), t)

    @staticmethod
    def _fraction(d: Device, distance: float) -> float | None:
        try:
            empty, full = float(d.tank["empty_m"]), float(d.tank["full_m"])
        except (KeyError, TypeError, ValueError):
            return None
        if empty <= full:
            return None
        return round(min(1.0, max(0.0, (empty - distance) / (empty - full))), 4)

    # ---- commands ----
    def _ack(self, d: Device, channel: str, metric: str, cid: str | None, ok: bool, err: str | None = None) -> None:
        if cid:
            self._client.publish(f"{self._base(d)}/{channel}/{metric}/ack",
                                 json.dumps(schema.build_ack(cid, ok, err=err)), qos=1)

    def _on_command(self, parts: list[str], raw: bytes) -> None:
        d = self._by_child(parts[2])
        if d is None:
            return
        channel, metric = parts[3], parts[4]
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            payload = raw.decode(errors="replace").strip()
        if metric == "device.name" and channel == "main":
            self._rename(d, payload)
            return
        try:
            value, meta = schema.parse_command(payload)
        except schema.SchemaError:
            return
        cid = meta.get("id")
        w = d.profile.writable.get((channel, metric)) if d.profile else None
        if w is None:
            self._ack(d, channel, metric, cid, False, "not_writable")
            return
        try:
            schema._check_commanded_value(metric, value)
            data = w.encode[_key(value)]
        except (schema.SchemaError, KeyError):
            self._ack(d, channel, metric, cid, False, "out_of_range")
            return
        down = {"devEui": d.dev_eui, "confirmed": w.confirmed, "fPort": w.fport,
                "data": base64.b64encode(data).decode()}
        self._src.publish(f"{self.prefix}/{d.app}/device/{d.dev_eui}/command/down", json.dumps(down), qos=1)
        with self._lock:
            # the newest command for a point replaces one still waiting (ChirpStack sends both,
            # in order, so the device ends in the newest state)
            d.pending[(channel, metric)] = [value, cid, self._clock() + self.command_timeout]

    def _confirm(self, d: Device, channel: str, metric: str, value: Any) -> str | None:
        """The device reports the commanded state: ack the command, and return its id."""
        with self._lock:
            p = d.pending.get((channel, metric))
            if p is None or p[0] != value:
                return None
            del d.pending[(channel, metric)]
        self._ack(d, channel, metric, p[1], True)
        return p[1]

    def _expire_commands(self) -> None:
        now = self._clock()
        late = []
        with self._lock:
            for d in self.devices.values():
                for k, p in list(d.pending.items()):
                    if p[2] <= now:
                        late.append((d, k, p))
                        del d.pending[k]
        for d, (channel, metric), p in late:
            self._ack(d, channel, metric, p[1], False, "unreachable")

    def _rename(self, d: Device, payload: Any) -> None:
        value = payload.get("v") if isinstance(payload, dict) else payload
        name = " ".join(str(value or "").split())
        if not NAME_OK.match(name):
            return
        d.name = name
        with self._lock:
            self._dirty = True
        self._client.publish(f"{self._base(d)}/$meta", json.dumps(self._descriptor(d)), qos=1, retain=True)
        try:
            self.hub.register(RADIO, d.dev_eui, child=d.child, name=name)
        except Exception as e:  # noqa: BLE001
            print(f"hub: could not save the name of {d.child}: {e}")


# ── adding devices: ChirpStack's API ─────────────────────────────────────────


class ChirpStackError(RuntimeError):
    def __init__(self, status: int, detail: Any):
        super().__init__(f"ChirpStack API {status}: {detail}")
        self.status = status


class ChirpStackApi(Protocol):
    """What adding a device needs from ChirpStack. RestChirpStack is the real one; tests fake it."""

    def tenants(self) -> list[dict]: ...
    def applications(self, tenant_id: str) -> list[dict]: ...
    def create_application(self, tenant_id: str, name: str) -> str: ...
    def device_profiles(self, tenant_id: str) -> list[dict]: ...
    def create_device(self, *, dev_eui: str, join_eui: str, name: str, application_id: str,
                      device_profile_id: str, tags: dict[str, str]) -> None: ...
    def set_keys(self, dev_eui: str, app_key: str) -> None: ...
    def create_gateway(self, *, gateway_id: str, name: str, tenant_id: str) -> None: ...


Http = Callable[[str, str, dict | None, dict], tuple[int, Any]]


def _urllib_http(method: str, url: str, body: dict | None, headers: dict) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", "Accept": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None


class RestChirpStack:
    """ChirpStack v4's REST API (the chirpstack-rest-api proxy in front of its gRPC API), with an
    API key made in ChirpStack (`chirpstack -c /etc/chirpstack create-api-key --name hub`)."""

    def __init__(self, url: str, token: str, *, http: Http | None = None):
        self.url = url.rstrip("/")
        self._auth = {"Grpc-Metadata-Authorization": f"Bearer {token.strip()}"}
        self._http = http or _urllib_http

    def _call(self, method: str, path: str, body: dict | None = None) -> Any:
        status, reply = self._http(method, f"{self.url}{path}", body, self._auth)
        if status // 100 != 2:
            # the reply only, never the request: a request may carry an AppKey
            detail = reply.get("message") if isinstance(reply, dict) else reply
            raise ChirpStackError(status, detail)
        return reply or {}

    def tenants(self) -> list[dict]:
        return self._call("GET", "/api/tenants?limit=100").get("result") or []

    def applications(self, tenant_id: str) -> list[dict]:
        return self._call("GET", f"/api/applications?tenantId={tenant_id}&limit=100").get("result") or []

    def create_application(self, tenant_id: str, name: str) -> str:
        return self._call("POST", "/api/applications",
                          {"application": {"name": name, "tenantId": tenant_id,
                                           "description": "Microscale IoT core (chirpstack_bridge)"}})["id"]

    def device_profiles(self, tenant_id: str) -> list[dict]:
        return self._call("GET", f"/api/device-profiles?tenantId={tenant_id}&limit=500").get("result") or []

    def create_device(self, *, dev_eui: str, join_eui: str, name: str, application_id: str,
                      device_profile_id: str, tags: dict[str, str]) -> None:
        self._call("POST", "/api/devices", {"device": {
            "devEui": dev_eui, "joinEui": join_eui, "name": name, "applicationId": application_id,
            "deviceProfileId": device_profile_id, "tags": tags, "skipFcntCheck": False, "isDisabled": False}})

    def set_keys(self, dev_eui: str, app_key: str) -> None:
        # LoRaWAN 1.0.x (the sensors in the table): ChirpStack keeps the 1.0.x AppKey in nwkKey,
        # as its API documents; appKey is the separate LoRaWAN 1.1 key and stays unset
        self._call("POST", f"/api/devices/{dev_eui}/keys", {"deviceKeys": {"nwkKey": app_key}})

    def create_gateway(self, *, gateway_id: str, name: str, tenant_id: str) -> None:
        self._call("POST", "/api/gateways", {"gateway": {
            "gatewayId": gateway_id, "name": name, "tenantId": tenant_id, "statsInterval": 30}})


def parse_label(text: str) -> dict[str, str]:
    """A LoRa Alliance TR005 QR label, `LW:D0:<JoinEUI>:<DevEUI>:<profile id>[:options]`. The QR has
    no AppKey: that comes from the maker's sheet, and is given separately."""
    parts = text.strip().split(":")
    if len(parts) < 4 or parts[0].upper() != "LW" or parts[1].upper() != "D0":
        raise ValueError("not a LoRaWAN TR005 label (LW:D0:<JoinEUI>:<DevEUI>:...)")
    join, dev = norm_eui(parts[2]), norm_eui(parts[3])
    if not (join and dev):
        raise ValueError("the label's JoinEUI and DevEUI must be 16 hex digits each")
    return {"join_eui": join, "dev_eui": dev}


def add_device(api: ChirpStackApi, table: dict[str, Profile], *, dev_eui: str, join_eui: str, app_key: str,
               profile: str, name: str | None, tenant_id: str | None = None,
               application_id: str | None = None, device_profile_id: str | None = None) -> dict[str, str]:
    """Create a device in ChirpStack, ready to join. Returns what to tell the installer (never the key)."""
    dev, join = norm_eui(dev_eui), norm_eui(join_eui)
    key = re.sub(r"[^0-9a-fA-F]", "", app_key or "").lower()
    if not dev:
        raise ValueError("DevEUI must be 16 hex digits")
    if not join:
        raise ValueError("JoinEUI (AppEUI) must be 16 hex digits")
    if not KEY_RE.match(key):
        raise ValueError("the AppKey must be 32 hex digits")      # never echo what was given
    row = table.get(profile)
    if row is None:
        raise ValueError(f"no profile {profile!r} in lorawan-profiles.yaml ({', '.join(sorted(table))})")
    if not tenant_id:
        tenants = api.tenants()
        if len(tenants) != 1:
            raise ValueError("give chirpstack.api.tenant_id: ChirpStack has "
                             f"{len(tenants)} tenants")
        tenant_id = tenants[0]["id"]
    if not application_id:
        apps = api.applications(tenant_id)
        mine = [a for a in apps if a.get("name") == "microscale"]
        application_id = mine[0]["id"] if mine else api.create_application(tenant_id, "microscale")
    if not device_profile_id:
        found = [p for p in api.device_profiles(tenant_id) if profile_for_name(table, p.get("name")) is row]
        if not found:
            raise ValueError(f"no ChirpStack device profile for {profile} (one named like "
                             f"{row.match[0] if row.match else profile}, EU868, with the maker's codec): "
                             f"make it in ChirpStack, or give --device-profile-id")
        device_profile_id = found[0]["id"]
    api.create_device(dev_eui=dev, join_eui=join, name=name or child_id(dev), application_id=application_id,
                      device_profile_id=device_profile_id, tags={"microscale_profile": profile})
    api.set_keys(dev, key)
    return {"dev_eui": dev, "child": child_id(dev), "application_id": application_id,
            "device_profile_id": device_profile_id, "profile": profile}


def _api_from(cfg: dict) -> tuple[RestChirpStack, dict]:
    a = ((cfg.get("chirpstack") or {}).get("api")) or {}
    token = _secret(a, "token") or os.environ.get("CHIRPSTACK_API_TOKEN")
    if not a.get("url") or not token:
        raise SystemExit("chirpstack.api needs url and token_file (an API key made in ChirpStack)")
    return RestChirpStack(a["url"], token), a


def _read_app_key(path: str | None) -> str:
    if path == "-":
        return sys.stdin.readline().strip()
    if path:
        return Path(path).read_text().strip()
    if os.environ.get("LORAWAN_APP_KEY"):
        return os.environ["LORAWAN_APP_KEY"]
    return getpass.getpass("AppKey (32 hex digits, not shown): ")


def main() -> None:
    ap = argparse.ArgumentParser(description="ChirpStack (LoRaWAN) bridge")
    ap.add_argument("config", type=Path)
    sub = ap.add_subparsers(dest="cmd")
    add = sub.add_parser("add-device", help="create a LoRaWAN device in ChirpStack from its label")
    add.add_argument("--label", help="the TR005 QR text, LW:D0:<JoinEUI>:<DevEUI>:...")
    add.add_argument("--dev-eui")
    add.add_argument("--join-eui", help="also called AppEUI on older labels")
    add.add_argument("--app-key-file", help="a file holding the AppKey, or - for stdin; "
                                            "default: $LORAWAN_APP_KEY or a prompt. Never on the command line")
    add.add_argument("--profile", required=True, help="a row of schema/lorawan-profiles.yaml")
    add.add_argument("--name")
    add.add_argument("--device-profile-id")
    gw = sub.add_parser("add-gateway", help="register the gateway with ChirpStack (cloud ChirpStack)")
    gw.add_argument("--gateway-id", required=True)
    gw.add_argument("--name", default="hub gateway")
    sub.add_parser("profiles", help="the rows of the mapping table")
    args = ap.parse_args()
    if args.cmd == "profiles":
        for k, p in load_profiles().items():
            print(f"{k:<24} {p.family:<22} {', '.join(sorted({f.metric for f in p.fields}))}"
                  + ("  [writable]" if p.writable else ""))
        return
    if args.cmd in ("add-device", "add-gateway"):
        cfg = yaml.safe_load(args.config.read_text()) or {}
        api, a = _api_from(cfg)
        if args.cmd == "add-gateway":
            gid = norm_eui(args.gateway_id)
            if not gid:
                raise SystemExit("the gateway id is 16 hex digits (the concentrator's EUI)")
            tenant = a.get("tenant_id") or api.tenants()[0]["id"]
            api.create_gateway(gateway_id=gid, name=args.name, tenant_id=tenant)
            print(f"gateway {gid} added")
            return
        eui = {"dev_eui": args.dev_eui, "join_eui": args.join_eui}
        if args.label:
            eui = parse_label(args.label)
        try:
            got = add_device(api, load_profiles(), dev_eui=eui["dev_eui"] or "", join_eui=eui["join_eui"] or "",
                             app_key=_read_app_key(args.app_key_file), profile=args.profile, name=args.name,
                             tenant_id=a.get("tenant_id"), application_id=a.get("application_id"),
                             device_profile_id=args.device_profile_id)
        except (ValueError, ChirpStackError) as e:
            raise SystemExit(str(e))
        print(f"added {got['dev_eui']} ({got['profile']}): it is {got['child']} on the hub once it joins. "
              f"Power it on near the gateway.")
        return
    ChirpStackBridge(args.config).run()


if __name__ == "__main__":
    main()
