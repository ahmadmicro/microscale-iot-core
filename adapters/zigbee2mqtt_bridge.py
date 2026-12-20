"""
Generic Zigbee2MQTT bridge — path B in docs/device-integration.md, for the whole Zigbee family.

Zigbee2MQTT (running on the edge host with an EFR32 coordinator — ZB-GW04 dongle or a flashed
ZB-GW03) publishes every paired Zigbee device as JSON on `zigbee2mqtt/<friendly_name>`. This
bridge maps those payloads to canonical `ms/<site>/<device>/<channel>/<metric>` envelopes, so
Aqara sensors, wall switches, smart plugs, terminal-block relays, and bulbs all become config
rows — no per-device code.

    python -m adapters.zigbee2mqtt_bridge                 # uses adapters/zigbee2mqtt_bridge.yaml
    python -m adapters.zigbee2mqtt_bridge path/to/config.yaml

Relay writes (`.../device.relay/cmd`) are forwarded as `zigbee2mqtt/<name>/set {"state": ...}`;
the confirmed state comes back in the device's next Z2M publish (never echoed optimistically).
Enable `availability` in Zigbee2MQTT so `$online` tracks battery devices dropping off.

HUB MODE (docs/radios.md §3): with a `hub:` block the bridge logs in with ONE hub key instead of
an edge token, and needs no row per device. It reads Zigbee2MQTT's own device list
(`zigbee2mqtt/bridge/devices`), registers every paired device with the provisioning API as a
child of the hub (`zb-<last 6 hex of its IEEE address>`), and reconnects once with the token
that covers them; the hub itself is a device too (`hub.children`, `hub.permit_join`, role
gateway). Writing seconds to `ms/<site>/<hub>/main/hub.permit_join/cmd` opens joining ("Add a
device"); 0 closes it. Rows under `devices:` are optional then: overrides matched by `ieee:` or
`name:` (a nicer id, the energy `source`, `exclude`).

    hub:
      api: https://iot.example.com/api
      key_file: /etc/microscale/hub.key       # or key: ..., or the HUB_KEY environment variable
    broker:   { url: wss://iot.example.com/mqtt }   # canonical side: logs in with the hub token
    source_broker: { host: localhost, port: 1883 }  # Zigbee2MQTT's own broker
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

# allow running from the repo root with the sdk on the path
sys.path.insert(0, "sdk")

import paho.mqtt.client as mqtt  # noqa: E402
import yaml  # noqa: E402

from iotcore import schema  # noqa: E402
from iotcore.broker import connect_kwargs, make_client  # noqa: E402
from iotcore.hub import HubSession  # noqa: E402

DEFAULT_CONFIG = Path(__file__).with_name("zigbee2mqtt_bridge.yaml")

# Z2M sensor field → (canonical metric, converter). Applied to every device.
SENSOR_MAP: dict[str, tuple[str, Any]] = {
    "temperature":     ("environment.temperature", float),
    "humidity":        ("environment.humidity", float),
    "pressure":        ("environment.pressure", float),          # Z2M reports hPa
    "illuminance_lux": ("environment.illuminance", float),
    "occupancy":       ("environment.occupancy", lambda v: 1 if v else 0),
    "contact":         ("environment.contact", lambda v: "closed" if v else "open"),
    "water_leak":      ("environment.leak", bool),
    "co2":             ("environment.co2", float),               # ppm
    "flow":            ("flow.volumetric", float),               # Z2M reports m³/h
    "battery":         ("device.battery", float),
}

# Mains metering fields — only mapped when the config row sets `power_metering: true`,
# because battery sensors also report a `voltage` (their cell, in mV) that must NOT
# land on electrical.voltage.
ELECTRICAL_MAP: dict[str, tuple[str, float]] = {
    "power":   ("electrical.active_power", 1.0),
    "voltage": ("electrical.voltage", 1.0),
    "current": ("electrical.current", 1.0),
    "energy":  ("electrical.energy", 1000.0),  # Z2M reports kWh; canonical is W.h
}


class Device:
    def __init__(self, device_id: str, cfg: dict[str, Any]):
        self.device_id = device_id
        self.name = str(cfg["name"])                     # Z2M friendly_name
        self.model = str(cfg.get("model", "zigbee.generic"))
        self.source = cfg.get("source")
        self.relay = bool(cfg.get("relay", False))
        self.power_metering = bool(cfg.get("power_metering", False))
        self.light = bool(cfg.get("light", False))
        # Metrics to withhold for this device. Z2M's auto-generated definitions can surface
        # a raw ZCL counter without the device's divisor applied — publishing that as a
        # canonical reading puts a number into history that is simply untrue. Withhold it
        # until the device is benched, rather than shipping a plausible-looking lie.
        self.exclude = set(cfg.get("exclude") or ())
        # Sensor metrics are not knowable from config — any Zigbee device may report any
        # of them. Learn them from what the device actually sends, so $meta describes the
        # device rather than the union of everything the bridge could theoretically map.
        self.seen: set[tuple[str, str]] = set()      # (channel, metric)
        # Named endpoints (a Forge board's converter names each after its part): Z2M property
        # -> (field, channel), and the channels whose switch is a relay. Learnt from exposes.
        self.endpoint_fields: dict[str, tuple[str, str]] = dict(cfg.get("endpoint_fields") or {})
        self.relay_channels: list[str] = list(cfg.get("relay_channels") or [])
        # behind a hub: the hub's id, and the device's IEEE address (descriptor via/address)
        self.via: str | None = cfg.get("via")
        self.ieee: str | None = cfg.get("ieee")


IEEE_NAME = re.compile(r"^0x[0-9a-fA-F]{16}$")      # Z2M's default friendly name
NAME_OK = re.compile(r"^[\w][\w .,'()&-]{0,39}$")     # what people call a device; no / + #


def spoken_name(friendly: str | None) -> str | None:
    """The name people gave a device, or None while it still has Z2M's default (its IEEE)."""
    return friendly if friendly and not IEEE_NAME.match(friendly) else None


def child_id(ieee: str) -> str:
    """The provisioning API's default id for a Zigbee child (historian/provision.child_id)."""
    return "zb-" + re.sub(r"[^0-9a-f]", "", ieee.lower().removeprefix("0x"))[-6:]


def _model_of(entry: dict[str, Any]) -> str:
    d = entry.get("definition") or {}
    vendor = str(d.get("vendor") or entry.get("manufacturer") or "zigbee")
    model = str(d.get("model") or entry.get("model_id") or "generic")
    return re.sub(r"[^a-z0-9._-]+", "-", f"{vendor}.{model}".lower()).strip("-")


def _flags_of(entry: dict[str, Any]) -> dict[str, Any]:
    """What a device can do, from its Z2M `exposes`: a switch is a relay, a light a light,
    a power or energy reading means mains metering (never a battery cell's voltage).

    An expose on a NAMED endpoint (a Forge board, whose converter names each endpoint after
    its part: `temperature_dht22` on endpoint `dht22`) is a reading on that channel, and a
    switch there a relay on that channel."""
    flags: dict[str, Any] = {"relay": False, "light": False, "power_metering": False,
                             "endpoint_fields": {}, "relay_channels": []}

    def walk(items: list, inherited: str | None = None) -> None:
        for e in items or []:
            if not isinstance(e, dict):
                continue
            t, prop = e.get("type"), e.get("property")
            ep = e.get("endpoint") or inherited
            if t == "light":
                flags["light"] = flags["relay"] = True
            elif t == "switch":
                if ep:
                    if ep not in flags["relay_channels"]:
                        flags["relay_channels"].append(ep)
                else:
                    flags["relay"] = True
            if prop in ("power", "energy"):
                flags["power_metering"] = True
            if ep and prop:
                field = e.get("name") or (prop[: -len(ep) - 1] if prop.endswith("_" + ep) else prop)
                flags["endpoint_fields"][prop] = (field, ep)
            walk(e.get("features") or [], ep)

    walk((entry.get("definition") or {}).get("exposes") or [])
    return flags


class Zigbee2MqttBridge:
    def __init__(self, config_path: Path, *, http=None):  # noqa: ANN001 — http: tests only
        cfg = yaml.safe_load(config_path.read_text())
        self.host: str = cfg.get("broker", {}).get("host", "localhost")
        self.port: int = int(cfg.get("broker", {}).get("port", 1883))
        self.z2m_base: str = cfg.get("z2m_base", "zigbee2mqtt")
        self._lock = threading.RLock()
        self._seq: dict[tuple[str, str, str], int] = {}
        hub = cfg.get("hub")
        self.hub: HubSession | None = None
        if hub:
            key = hub.get("key") or os.environ.get("HUB_KEY") or (
                Path(hub["key_file"]).read_text() if hub.get("key_file") else "")
            if not key.strip():
                raise SystemExit("hub mode needs a hub key: hub.key, hub.key_file or HUB_KEY")
            self.hub = HubSession(hub["api"], key, http=http)
            self.hub.login()        # the site and the hub's id come from its key
            if cfg.get("site") and cfg["site"] != self.hub.site:
                raise SystemExit(f"config says site {cfg['site']!r}, the hub key is for {self.hub.site!r}")
            self.site: str = self.hub.site
            self.hub_id: str = self.hub.hub
            # rows are overrides now, found by IEEE address or Z2M friendly name
            self._overrides = {did: dcfg for did, dcfg in (cfg.get("devices") or {}).items()}
            self.devices: list[Device] = []
            self._z2m: dict[str, dict] = {}         # ieee -> latest bridge/devices entry
            self._pending: dict[str, dict] = {}     # ieee -> entry waiting for registration
            self._permit_left = 0
        else:
            self.site = cfg["site"]
            self.hub_id = ""
            self.devices = [Device(did, dcfg) for did, dcfg in cfg["devices"].items()]
        self._index()
        # `broker` is where CANONICAL envelopes go (a cloud broker, typically). Zigbee2MQTT
        # publishes its vendor topics on the gateway's own broker, usually a different one:
        # an edge token has no business publishing raw zigbee2mqtt/# to the cloud, and the
        # cloud never sees it anyway. `source_broker` names that local one; omit it and a
        # single connection serves both, as before.
        broker = cfg.get("broker", {})
        self._broker = connect_kwargs(broker.get("url"), self.host, self.port)
        self.host, self.port = self._broker.host, self._broker.port
        if self.hub:
            # the hub logs in as itself: its token is the password, and goes on the will
            self._client = make_client(f"{self.site}.{self.hub_id}", self._broker,
                                       username=self.hub.username, password=self.hub.token)
            self._client.will_set(f"ms/{self.site}/{self.hub_id}/$online", "false", qos=1, retain=True)
            self.hub.token_changed()    # this token is the one we connect with
        else:
            self._client = make_client(f"{self.site}.z2m-bridge", self._broker,
                                       username=broker.get("username"),
                                       password=broker.get("password"))
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message

        # Additional canonical destinations. A gateway usually wants its readings BOTH
        # upstream and on its own broker, so a local dashboard keeps working when the
        # link to the cloud is down — the whole point of putting a gateway on site.
        self._extra: list = []
        for i, extra in enumerate(cfg.get("also_publish") or []):
            eb = connect_kwargs(extra.get("url"), extra.get("host", "localhost"),
                                int(extra.get("port", 1883)))
            ec = make_client(f"{self.site}.z2m-bridge-{i}", eb,
                             username=extra.get("username"), password=extra.get("password"))
            ec.on_connect = self._on_connect          # same duties: $meta + /cmd
            ec.on_message = self._on_message
            self._extra.append((ec, eb))

        src = cfg.get("source_broker")
        if src:
            self._src_broker = connect_kwargs(src.get("url"), src.get("host", "localhost"),
                                              int(src.get("port", 1883)))
            self._src = make_client(f"{self.site}.z2m-bridge-src", self._src_broker,
                                    username=src.get("username"), password=src.get("password"))
            self._src.on_connect = self._on_src_connect
            self._src.on_message = self._on_message
        else:
            self._src_broker = self._broker
            self._src = self._client

    def _index(self) -> None:
        with self._lock:
            self._by_name = {d.name: d for d in self.devices}
            self._by_id = {d.device_id: d for d in self.devices}

    # ---- canonical side ----
    def _base(self, d: Device) -> str:
        return f"ms/{self.site}/{d.device_id}"

    def _publish_reading(self, d: Device, metric: str, value: Any, *,
                         channel: str = "main") -> None:
        if metric in d.exclude:
            return
        if metric in (m for m, _ in SENSOR_MAP.values()) and (channel, metric) not in d.seen:
            d.seen.add((channel, metric))
            for client in self._canonical_clients():   # $meta must stay truthful as we learn
                client.publish(f"{self._base(d)}/$meta", json.dumps(self._descriptor(d)),
                               qos=1, retain=True)
        key = (d.device_id, channel, metric)
        self._seq[key] = self._seq.get(key, 0) + 1
        # src is an energy-attribution dimension — stamp it on electrical readings only
        source = d.source if metric.startswith("electrical.") else None
        env = schema.build_envelope(metric, value, source=source, seq=self._seq[key])
        payload = json.dumps(env)
        topic = f"{self._base(d)}/{channel}/{metric}"
        for client in self._canonical_clients():
            client.publish(topic, payload, qos=1, retain=True)

    def _descriptor(self, d: Device) -> dict[str, Any]:
        points = sorted(m for ch, m in d.seen if ch == "main")
        if d.power_metering:
            points += [m for m, _ in ELECTRICAL_MAP.values()]
        if d.relay:
            points.append("device.relay")
        if d.light:
            points += ["light.brightness", "light.color_temp", "light.color"]
        points = [m for m in points if m not in d.exclude]
        desc = {
            "schema_version": schema.SCHEMA_VERSION,
            "device_id": d.device_id,
            "site": self.site,
            "model": d.model,
            "adapter": "zigbee2mqtt_bridge@0.1",
            "source": d.source,
            "online": True,
            "name": spoken_name(d.name) if d.via else None,
            "via": d.via,
            "radio": "zigbee" if d.via else None,
            "address": d.ieee if d.via else None,
            "channels": [{"id": "main", "points": points}],
        }
        # named endpoints: one channel each (a Forge board's parts)
        named = sorted({ch for ch, _ in d.seen if ch != "main"} | set(d.relay_channels))
        for ch in named:
            pts = sorted(m for c, m in d.seen if c == ch) + (["device.relay"] if ch in d.relay_channels else [])
            desc["channels"].append({"id": ch, "points": [m for m in pts if m not in d.exclude]})
        return {k: v for k, v in desc.items() if v is not None}

    def _hub_descriptor(self) -> dict[str, Any]:
        return {
            "schema_version": schema.SCHEMA_VERSION,
            "device_id": self.hub_id,
            "site": self.site,
            "model": "microscale.hub.zigbee2mqtt",
            "adapter": "zigbee2mqtt_bridge@0.2",
            "role": "gateway",
            "online": True,
            "channels": [{"id": "main", "points": ["hub.children", "hub.permit_join"]}],
        }

    def _publish_hub(self, metric: str, value: Any) -> None:
        key = (self.hub_id, "main", metric)
        self._seq[key] = self._seq.get(key, 0) + 1
        env = schema.build_envelope(metric, value, seq=self._seq[key])
        for client in self._canonical_clients():
            client.publish(f"ms/{self.site}/{self.hub_id}/main/{metric}", json.dumps(env),
                           qos=1, retain=True)

    def _canonical_clients(self):
        return [self._client, *(c for c, _ in self._extra)]

    # ---- lifecycle ----
    def run(self) -> None:
        if self.hub:
            self.start()
            while True:
                self.tick()
                time.sleep(1.0)
        self._connect_all()
        self._client.loop_forever()

    def start(self) -> None:
        """Hub mode: connect everything and run the network loops in threads; call tick()."""
        self._connect_all()
        self._client.loop_start()

    def tick(self) -> None:
        """Hub mode, every second or so: renew the token, register devices Z2M has paired,
        and reconnect when either minted a new token."""
        assert self.hub is not None
        self.hub.renew()
        with self._lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for entry in pending:
            self._register(entry)
        if self.hub.token_changed():
            # the broker reads the new children from the token, so reconnect with it — with the
            # network thread stopped: paho's reconnect() is not safe alongside its own loop, which
            # then reconnected a second time and dropped the subscriptions just made
            self._client.loop_stop()
            self._client.username_pw_set(self.hub.username, self.hub.token)
            try:
                self._client.reconnect()
            except OSError as e:
                print(f"hub: reconnect failed ({e}); the network loop keeps trying")
            self._client.loop_start()
        self._sync_known()

    def _connect_all(self) -> None:
        for client, broker in self._extra:
            client.connect(broker.host, broker.port, keepalive=30)
            client.loop_start()
        if self._src is not self._client:
            self._src.connect(self._src_broker.host, self._src_broker.port, keepalive=30)
            self._src.loop_start()
        self._client.connect(self.host, self.port, keepalive=30)
        print(f"zigbee2mqtt bridge: site={self.site} "
              f"{'hub=' + self.hub_id + ' ' if self.hub else ''}"
              f"devices={[d.device_id for d in self.devices]} "
              f"source={self._src_broker.host}:{self._src_broker.port} "
              f"canonical={self.host}:{self.port}")

    def _subscribe_source(self, client) -> None:  # noqa: ANN001
        if self.hub:
            for t in ("bridge/devices", "bridge/info", "bridge/response/device/rename"):
                client.subscribe(f"{self.z2m_base}/{t}", qos=1)
        with self._lock:
            devices = list(self.devices)
        for d in devices:
            # exact subscriptions (not a wildcard) so our own /set writes don't loop back
            client.subscribe(f"{self.z2m_base}/{d.name}", qos=1)
            client.subscribe(f"{self.z2m_base}/{d.name}/availability", qos=1)

    def _on_src_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        self._subscribe_source(client)

    def _on_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        if self.hub and client is self._client:
            client.publish(f"ms/{self.site}/{self.hub_id}/$meta",
                           json.dumps(self._hub_descriptor()), qos=1, retain=True)
            client.publish(f"ms/{self.site}/{self.hub_id}/$online", "true", qos=1, retain=True)
            client.subscribe(f"ms/{self.site}/{self.hub_id}/main/hub.permit_join/cmd", qos=1)
            self._publish_hub("hub.children", len(self.hub.children))
        with self._lock:
            devices = list(self.devices)
        for d in devices:
            client.publish(f"{self._base(d)}/$meta", json.dumps(self._descriptor(d)),
                           qos=1, retain=True)
            writable = (["device.relay"] if d.relay else []) + (
                ["light.brightness", "light.color_temp", "light.color"] if d.light else [])
            for metric in writable:
                client.subscribe(f"{self._base(d)}/main/{metric}/cmd", qos=1)
            for ch in d.relay_channels:
                client.subscribe(f"{self._base(d)}/{ch}/device.relay/cmd", qos=1)
            if d.via:
                client.subscribe(f"{self._base(d)}/main/device.name/cmd", qos=1)
        if self._src is client:          # single-broker mode: this client reads Z2M too
            self._subscribe_source(client)

    # ---- message routing ----
    def _on_message(self, client, userdata, msg):  # noqa: ANN001
        payload = msg.payload.decode(errors="replace")
        if msg.topic.startswith("ms/") and msg.topic.endswith("/cmd"):
            parts = msg.topic.split("/")
            if self.hub and parts[2] == self.hub_id:
                self._handle_hub_cmd(parts[4], payload)
            else:
                self._handle_cmd(parts, payload)
            return
        rel = msg.topic[len(self.z2m_base) + 1:]
        if self.hub and rel == "bridge/devices":
            self._handle_device_list(payload)
            return
        if self.hub and rel == "bridge/info":
            self._handle_info(payload)
            return
        if self.hub and rel == "bridge/response/device/rename":
            self._handle_rename_reply(payload)
            return
        with self._lock:
            by_name = self._by_name
        if rel.endswith("/availability"):
            d = by_name.get(rel[: -len("/availability")])
            if d is not None:
                self._handle_availability(d, payload)
        else:
            d = by_name.get(rel)
            if d is not None:
                self._handle_state(d, payload)

    def _handle_availability(self, d: Device, payload: str) -> None:
        # Z2M publishes either a bare "online"/"offline" or {"state": "online"} by version
        try:
            state = json.loads(payload).get("state", "")
        except (json.JSONDecodeError, AttributeError):
            state = payload.strip()
        for client in self._canonical_clients():
            client.publish(f"{self._base(d)}/$online",
                           "true" if state.lower() == "online" else "false",
                           qos=1, retain=True)

    def _handle_state(self, d: Device, payload: str) -> None:
        try:
            doc = json.loads(payload)
        except json.JSONDecodeError:
            return
        if not isinstance(doc, dict):
            return
        for field, (metric, conv) in SENSOR_MAP.items():
            if field in doc and doc[field] is not None:
                self._publish_reading(d, metric, conv(doc[field]))
        # older Z2M exposes lux as `illuminance` when no raw variant exists
        if "illuminance_lux" not in doc and isinstance(doc.get("illuminance"), (int, float)):
            self._publish_reading(d, "environment.illuminance", float(doc["illuminance"]))
        if d.power_metering:
            for field, (metric, scale) in ELECTRICAL_MAP.items():
                if isinstance(doc.get(field), (int, float)):
                    self._publish_reading(d, metric, doc[field] * scale)
        if d.relay and isinstance(doc.get("state"), str):
            self._publish_reading(d, "device.relay",
                                  "on" if doc["state"].upper() == "ON" else "off")
        if d.light:
            if isinstance(doc.get("brightness"), (int, float)):
                self._publish_reading(d, "light.brightness",
                                      round(doc["brightness"] / 254 * 100, 1))
            if isinstance(doc.get("color_temp"), (int, float)) and doc["color_temp"] > 0:
                # Z2M reports mireds; canonical is Kelvin
                self._publish_reading(d, "light.color_temp",
                                      round(1_000_000 / doc["color_temp"]))
            # color is write-only in 0.1: Z2M reports xy/hs coordinates, and converting
            # them back to an rgb-hex reading isn't worth the code until a dashboard needs it
        for prop, (field, ch) in d.endpoint_fields.items():
            v = doc.get(prop)
            if v is None:
                continue
            if field == "illuminance" and isinstance(v, (int, float)):
                field = "illuminance_lux"      # a named endpoint's illuminance is lux
            if field in SENSOR_MAP:
                metric, conv = SENSOR_MAP[field]
                self._publish_reading(d, metric, conv(v), channel=ch)
            elif field == "state" and ch in d.relay_channels and isinstance(v, str):
                self._publish_reading(d, "device.relay", "on" if v.upper() == "ON" else "off", channel=ch)

    def _handle_cmd(self, parts: list[str], payload: str) -> None:
        # ms/<site>/<device>/<channel>/<metric>/cmd
        device_id, channel, metric = parts[2], parts[3], parts[4]
        with self._lock:
            d = self._by_id.get(device_id)
        if d is None:
            return
        if metric == "device.name" and channel == "main" and d.via:
            self._rename(d, payload)
            return
        try:
            value = json.loads(payload)
        except json.JSONDecodeError:
            value = payload.strip()
        try:
            if metric == "device.relay" and channel in d.relay_channels:
                on = value in ("on", "ON", 1, True, "1")
                doc: dict[str, Any] = {f"state_{channel}": "ON" if on else "OFF"}
            elif channel != "main":
                return
            elif metric == "device.relay" and d.relay:
                on = value in ("on", "ON", 1, True, "1")
                doc = {"state": "ON" if on else "OFF"}
            elif metric == "light.brightness" and d.light:
                doc = {"brightness": max(0, min(254, round(float(value) * 254 / 100)))}
            elif metric == "light.color_temp" and d.light:
                doc = {"color_temp": round(1_000_000 / float(value))}  # Kelvin -> mireds
            elif metric == "light.color" and d.light:
                doc = {"color": {"hex": str(value)}}
            else:
                return
        except (TypeError, ValueError, ZeroDivisionError):
            return
        # writes go to the broker Zigbee2MQTT is actually listening on
        self._src.publish(f"{self.z2m_base}/{d.name}/set", json.dumps(doc), qos=1)

    # ---- hub mode: devices from Z2M, registered with the API ----
    def _override_for(self, entry: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
        ieee, name = entry.get("ieee_address"), entry.get("friendly_name")
        for did, row in self._overrides.items():
            if (row.get("ieee") and str(row["ieee"]).lower() == str(ieee).lower()) or \
               (row.get("name") and row["name"] == name):
                return did, row
        return None, {}

    def _handle_device_list(self, payload: str) -> None:
        try:
            entries = json.loads(payload)
        except json.JSONDecodeError:
            return
        if not isinstance(entries, list):
            return
        with self._lock:
            self._z2m = {}
            for e in entries:
                if not isinstance(e, dict) or e.get("type") == "Coordinator" or not e.get("ieee_address"):
                    continue
                if e.get("disabled") or e.get("interview_completed") is False:
                    continue        # half-paired: wait for Z2M's next list
                self._z2m[e["ieee_address"]] = e
                did, _ = self._override_for(e)
                if not self.hub.covers(did or child_id(e["ieee_address"])) and \
                        e["ieee_address"] not in self.hub.refused:
                    self._pending[e["ieee_address"]] = e

    def _register(self, entry: dict[str, Any]) -> None:
        did, row = self._override_for(entry)
        try:
            self.hub.register("zigbee", entry["ieee_address"], child=did, model=row.get("model") or _model_of(entry),
                              name=spoken_name(entry.get("friendly_name")))
        except Exception as e:  # noqa: BLE001 — the API down: try again on the next list
            print(f"hub: could not register {entry.get('friendly_name')}: {e}")

    def _sync_known(self) -> None:
        """Every device Z2M lists and the hub's token covers becomes a Device (once); a renamed
        device follows its new friendly name."""
        added: list[Device] = []
        renamed: list[tuple[Device, str]] = []
        with self._lock:
            have = {d.ieee: d for d in self.devices}
            for ieee, e in self._z2m.items():
                did, row = self._override_for(e)
                did = did or child_id(ieee)
                if not self.hub.covers(did):
                    continue
                d = have.get(ieee)
                if d is not None:
                    new = e.get("friendly_name") or d.name
                    if new != d.name:
                        renamed.append((d, d.name))
                        d.name = new
                    continue
                cfg = {**_flags_of(e), "model": _model_of(e), **row,
                       "name": e.get("friendly_name") or ieee, "via": self.hub_id, "ieee": ieee}
                d = Device(did, cfg)
                self.devices.append(d)
                added.append(d)
            if added or renamed:
                self._index()
        for d, old in renamed:
            # Z2M now publishes under the new name: follow it, and tell everyone the name
            self._src.unsubscribe([f"{self.z2m_base}/{old}", f"{self.z2m_base}/{old}/availability"])
            self._src.subscribe(f"{self.z2m_base}/{d.name}", qos=1)
            self._src.subscribe(f"{self.z2m_base}/{d.name}/availability", qos=1)
            for client in self._canonical_clients():
                client.publish(f"{self._base(d)}/$meta", json.dumps(self._descriptor(d)), qos=1, retain=True)
            try:    # the API keeps the name too, for phones, speakers and HEM
                self.hub.register("zigbee", d.ieee, child=d.device_id, name=spoken_name(d.name))
            except Exception as ex:  # noqa: BLE001 — the API down: Z2M still has it
                print(f"hub: could not save the name of {d.device_id}: {ex}")
        if added:
            for client in self._canonical_clients():
                self._on_connect(client, None, None, 0)     # $meta + cmd subscriptions
            if self._src is not self._client:
                self._subscribe_source(self._src)
            self._publish_hub("hub.children", len(self.hub.children))

    def _rename(self, d: Device, payload: str) -> None:
        """"Name it" from the dashboard (ms/<site>/<child>/main/device.name/cmd): Zigbee2MQTT
        renames the device, which also renames it in Home Assistant; when Z2M lists it under the
        new name, _sync_known follows it, republishes $meta and saves the name with the API."""
        try:
            value = json.loads(payload)
        except json.JSONDecodeError:
            value = payload
        if isinstance(value, dict):
            value = value.get("v")
        name = " ".join(str(value or "").split())
        if not NAME_OK.match(name) or IEEE_NAME.match(name):
            print(f"hub: name {name!r} for {d.device_id} refused: 1-40 letters, digits, spaces, - . , ' ( ) &")
            return
        with self._lock:
            taken = any(o is not d and o.name.casefold() == name.casefold() for o in self.devices)
        if taken or name == d.name:
            if taken:
                print(f"hub: name {name!r} for {d.device_id} refused: another device has it")
            return
        self._src.publish(f"{self.z2m_base}/bridge/request/device/rename",
                          json.dumps({"from": d.ieee, "to": name, "homeassistant_rename": True}), qos=1)

    def _handle_rename_reply(self, payload: str) -> None:
        try:
            reply = json.loads(payload)
        except json.JSONDecodeError:
            return
        if isinstance(reply, dict) and reply.get("status") == "error":
            print(f"hub: Zigbee2MQTT refused a rename: {reply.get('error')}")

    def _handle_hub_cmd(self, metric: str, payload: str) -> None:
        if metric != "hub.permit_join":
            return
        try:
            value = json.loads(payload)
        except json.JSONDecodeError:
            value = payload.strip()
        if isinstance(value, dict):
            value = value.get("v")
        if value in (True, "on", "ON"):
            seconds = 120
        elif value in (False, None, "off", "OFF"):
            seconds = 0
        else:
            try:
                seconds = max(0, min(254, int(float(value))))
            except (TypeError, ValueError):
                return
        # Zigbee2MQTT 2.x takes {"time": s}; 1.x needed "value" too and ignores nothing else
        self._src.publish(f"{self.z2m_base}/bridge/request/permit_join",
                          json.dumps({"time": seconds, "value": seconds > 0}), qos=1)

    def _handle_info(self, payload: str) -> None:
        try:
            info = json.loads(payload)
        except json.JSONDecodeError:
            return
        if not isinstance(info, dict) or "permit_join" not in info:
            return
        left = 0
        if info["permit_join"]:
            end = info.get("permit_join_end")               # 2.x: epoch ms
            if isinstance(end, (int, float)):
                left = max(0, round(end / 1000 - time.time()))
            elif isinstance(info.get("permit_join_timeout"), (int, float)):   # 1.x: seconds
                left = int(info["permit_join_timeout"])
            else:
                left = 254
        left = min(254, left)
        if left != self._permit_left or left:
            self._permit_left = left
            self._publish_hub("hub.permit_join", left)


def main() -> None:
    config = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CONFIG
    try:
        Zigbee2MqttBridge(config).run()
    except KeyboardInterrupt:
        print("\nstopping")


if __name__ == "__main__":
    main()
