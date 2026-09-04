"""
Generic Shelly Gen2/Gen3 bridge — path B, for the whole Shelly family.

Shelly devices speak MQTT natively to *your* broker, so no polling and no vendor cloud: this
bridge only has to translate their component payloads into canonical envelopes. That makes the
whole range a config row each — the Pro 3EM clamp meter that measures a house's total draw, the
Plus/Pro 1PM and 2PM relays, the PM Mini, the Plug S.

    python -m adapters.shelly_bridge                  # uses adapters/shelly_bridge.yaml
    python -m adapters.shelly_bridge path/to/config.yaml

Two things about Gen2 MQTT that decide whether this works at all:

  * The device publishes component status TWO ways. `<prefix>/events/rpc` carries NotifyStatus
    and is ON by default; `<prefix>/status/<component>` is richer but its `status_ntf` flag
    defaults to OFF. This bridge consumes both, so it works on a device straight out of the
    box and gets better if you enable status notifications.
  * Writes go out as JSON-RPC on `<prefix>/rpc` and the device REPLIES on `<src>/rpc`. That
    reply is a genuine device-level acknowledgement, so a relay write here is confirmed by the
    hardware rather than echoed optimistically — and it becomes a canonical `/ack`.

SCOPE: Gen2 and Gen3 only. Gen1 devices (the original Shelly EM/3EM/1PM) use a completely
different topic scheme AND report energy in watt-minutes rather than watt-hours; mapping them
with these tables would put numbers into history that are wrong by a factor of 60. They need
their own bridge.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# allow running from the repo root with the sdk on the path
sys.path.insert(0, "sdk")

import paho.mqtt.client as mqtt  # noqa: E402
import yaml  # noqa: E402

from iotcore import schema  # noqa: E402
from iotcore.broker import connect_kwargs, make_client  # noqa: E402

DEFAULT_CONFIG = Path(__file__).with_name("shelly_bridge.yaml")

# payload key (dotted for nested) -> (canonical metric, channel suffix, scale)
# A channel of "" means the component's own channel; "L1"/"L2"/"L3" pin a phase.
Field = tuple[str, str, float]

# Pro 3EM — three-phase clamp meter. Phases a/b/c publish on L1/L2/L3 and the totals on
# main, matching the convention the Orno Modbus meter already established.
EM3_STATUS: dict[str, Field] = {
    "a_voltage": ("electrical.voltage", "L1", 1.0),
    "b_voltage": ("electrical.voltage", "L2", 1.0),
    "c_voltage": ("electrical.voltage", "L3", 1.0),
    "a_current": ("electrical.current", "L1", 1.0),
    "b_current": ("electrical.current", "L2", 1.0),
    "c_current": ("electrical.current", "L3", 1.0),
    "a_act_power": ("electrical.active_power", "L1", 1.0),
    "b_act_power": ("electrical.active_power", "L2", 1.0),
    "c_act_power": ("electrical.active_power", "L3", 1.0),
    "a_aprt_power": ("electrical.apparent_power", "L1", 1.0),
    "b_aprt_power": ("electrical.apparent_power", "L2", 1.0),
    "c_aprt_power": ("electrical.apparent_power", "L3", 1.0),
    "a_pf": ("electrical.power_factor", "L1", 1.0),
    "b_pf": ("electrical.power_factor", "L2", 1.0),
    "c_pf": ("electrical.power_factor", "L3", 1.0),
    "a_freq": ("electrical.frequency", "L1", 1.0),
    "total_current": ("electrical.current", "main", 1.0),
    "total_act_power": ("electrical.active_power", "main", 1.0),
    "total_aprt_power": ("electrical.apparent_power", "main", 1.0),
}

# emdata:0 — cumulative counters. Gen2 reports these in Wh, which IS the canonical unit;
# do not "convert" them.
EM3_DATA: dict[str, Field] = {
    "a_total_act_energy": ("electrical.energy", "L1", 1.0),
    "b_total_act_energy": ("electrical.energy", "L2", 1.0),
    "c_total_act_energy": ("electrical.energy", "L3", 1.0),
    "a_total_act_ret_energy": ("electrical.energy_export", "L1", 1.0),
    "b_total_act_ret_energy": ("electrical.energy_export", "L2", 1.0),
    "c_total_act_ret_energy": ("electrical.energy_export", "L3", 1.0),
    "total_act": ("electrical.energy", "main", 1.0),
    "total_act_ret": ("electrical.energy_export", "main", 1.0),
}

# em1:N — one independent single-phase channel per component (Pro EM-50, EM Gen3).
EM1_STATUS: dict[str, Field] = {
    "voltage": ("electrical.voltage", "", 1.0),
    "current": ("electrical.current", "", 1.0),
    "act_power": ("electrical.active_power", "", 1.0),
    "aprt_power": ("electrical.apparent_power", "", 1.0),
    "pf": ("electrical.power_factor", "", 1.0),
    "freq": ("electrical.frequency", "", 1.0),
}
EM1_DATA: dict[str, Field] = {
    "total_act_energy": ("electrical.energy", "", 1.0),
    "total_act_ret_energy": ("electrical.energy_export", "", 1.0),
}

# switch:N — relay with metering (Plus/Pro 1PM, 2PM, Plug S)
SWITCH_STATUS: dict[str, Field] = {
    "output": ("device.relay", "", 1.0),
    "apower": ("electrical.active_power", "", 1.0),
    "voltage": ("electrical.voltage", "", 1.0),
    "current": ("electrical.current", "", 1.0),
    "freq": ("electrical.frequency", "", 1.0),
    "aenergy.total": ("electrical.energy", "", 1.0),
    "temperature.tC": ("environment.temperature", "", 1.0),
}

# pm1:N — metering only, no relay (PM Mini Gen3)
PM1_STATUS: dict[str, Field] = {
    "voltage": ("electrical.voltage", "", 1.0),
    "current": ("electrical.current", "", 1.0),
    "apower": ("electrical.active_power", "", 1.0),
    "freq": ("electrical.frequency", "", 1.0),
    "aenergy.total": ("electrical.energy", "", 1.0),
}

SENSOR_STATUS: dict[str, dict[str, Field]] = {
    "temperature": {"tC": ("environment.temperature", "", 1.0)},
    "humidity": {"rh": ("environment.humidity", "", 1.0)},
}

# profile -> component prefix -> field map
PROFILES: dict[str, dict[str, dict[str, Field]]] = {
    "em3": {"em": EM3_STATUS, "emdata": EM3_DATA},
    "em1": {"em1": EM1_STATUS, "em1data": EM1_DATA},
    "switch": {"switch": SWITCH_STATUS},
    "pm1": {"pm1": PM1_STATUS},
    "sensor": SENSOR_STATUS,
}


def dig(payload: dict[str, Any], key: str) -> Any:
    """Fetch a possibly-nested key: `aenergy.total`, `temperature.tC`."""
    node: Any = payload
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


class Device:
    def __init__(self, device_id: str, cfg: dict[str, Any]):
        self.device_id = device_id
        self.topic = str(cfg["topic"]).rstrip("/")       # the device's MQTT topic prefix
        self.model = str(cfg.get("model", "shelly.generic"))
        self.profile = str(cfg.get("profile", "switch"))
        if self.profile not in PROFILES:
            raise ValueError(f"{device_id}: unknown Shelly profile {self.profile!r} "
                             f"(expected one of {sorted(PROFILES)})")
        self.source = cfg.get("source")
        self.relay = bool(cfg.get("relay", False))
        # Component index -> canonical channel. A two-channel EM measures two DIFFERENT
        # circuits, so leaving both on `main` would silently add them together downstream.
        self.channels = {int(k): str(v) for k, v in (cfg.get("channels") or {}).items()}
        self.exclude = set(cfg.get("exclude") or ())
        self.seen: set[tuple[str, str]] = set()          # (channel, metric) actually observed

    def channel_for(self, component_index: int, suffix: str) -> str:
        if suffix:                                        # a pinned phase, or "main"
            return suffix
        return self.channels.get(component_index, "main")


class ShellyBridge:
    def __init__(self, config_path: Path):
        cfg = yaml.safe_load(config_path.read_text())
        self.site: str = cfg["site"]
        self.devices = [Device(did, d) for did, d in cfg["devices"].items()]
        self._by_topic = {d.topic: d for d in self.devices}
        self._seq: dict[tuple[str, str, str], int] = {}
        # Where the device sends its RPC replies. Unique per bridge instance so two bridges
        # on one broker cannot read each other's acknowledgements.
        self.rpc_src: str = cfg.get("rpc_src", f"ms-shelly-{self.site}")
        self._rpc_id = 0
        self._pending: dict[int, tuple[Device, str, str, str]] = {}   # id -> (dev, metric, ch, cid)

        broker = cfg.get("broker", {})
        self._broker = connect_kwargs(broker.get("url"), broker.get("host", "localhost"),
                                      int(broker.get("port", 1883)))
        self.host, self.port = self._broker.host, self._broker.port
        self._client = make_client(f"{self.site}.shelly-bridge", self._broker,
                                   username=broker.get("username"),
                                   password=broker.get("password"))
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message

        # Shellys publish to the LOCAL broker; canonical envelopes usually belong upstream.
        # Same split the Zigbee2MQTT bridge makes, and for the same reason: an edge token has
        # no business relaying raw vendor topics to the cloud.
        src = cfg.get("source_broker")
        if src:
            self._src_broker = connect_kwargs(src.get("url"), src.get("host", "localhost"),
                                              int(src.get("port", 1883)))
            self._src = make_client(f"{self.site}.shelly-bridge-src", self._src_broker,
                                    username=src.get("username"), password=src.get("password"))
            self._src.on_connect = self._on_src_connect
            self._src.on_message = self._on_message
        else:
            self._src_broker = self._broker
            self._src = self._client

    # ---- canonical side ----
    def _base(self, d: Device) -> str:
        return f"ms/{self.site}/{d.device_id}"

    def _descriptor(self, d: Device) -> dict[str, Any]:
        channels: dict[str, list[str]] = {}
        for channel, metric in sorted(d.seen):
            channels.setdefault(channel, []).append(metric)
        if d.relay:
            channels.setdefault(d.channel_for(0, ""), [])
            if "device.relay" not in channels[d.channel_for(0, "")]:
                channels[d.channel_for(0, "")].append("device.relay")
        desc = {
            "schema_version": schema.SCHEMA_VERSION,
            "device_id": d.device_id,
            "site": self.site,
            "model": d.model,
            "adapter": "shelly_bridge@0.1",
            "source": d.source,
            "role": "meter" if d.profile in ("em3", "em1", "pm1") else None,
            "online": True,
            "channels": [{"id": cid, "points": pts} for cid, pts in sorted(channels.items())],
        }
        return {k: v for k, v in desc.items() if v is not None}

    def _publish_meta(self, d: Device) -> None:
        self._client.publish(f"{self._base(d)}/$meta", json.dumps(self._descriptor(d)),
                             qos=1, retain=True)

    def _publish_reading(self, d: Device, metric: str, value: Any, channel: str,
                         cid: str | None = None) -> None:
        if metric in d.exclude:
            return
        if (channel, metric) not in d.seen:
            d.seen.add((channel, metric))
            self._publish_meta(d)            # $meta stays truthful as points are learned
        key = (d.device_id, channel, metric)
        self._seq[key] = self._seq.get(key, 0) + 1
        source = d.source if metric.startswith("electrical.") else None
        env = schema.build_envelope(metric, value, source=source, seq=self._seq[key], cid=cid)
        self._client.publish(f"{self._base(d)}/{channel}/{metric}", json.dumps(env),
                             qos=1, retain=True)

    # ---- translating a component payload ----
    def handle_component(self, d: Device, component: str, payload: dict[str, Any]) -> None:
        prefix, _, index = component.partition(":")
        fields = PROFILES[d.profile].get(prefix)
        if fields is None:
            return                                        # a component this profile ignores
        try:
            comp_index = int(index or 0)
        except ValueError:
            return
        for key, (metric, suffix, scale) in fields.items():
            raw = dig(payload, key)
            if raw is None:
                continue
            channel = d.channel_for(comp_index, suffix)
            if metric == "device.relay":
                self._publish_reading(d, metric, "on" if raw else "off", channel)
            else:
                self._publish_reading(d, metric, float(raw) * scale, channel)

    # ---- lifecycle ----
    def run(self) -> None:
        if self._src is not self._client:
            self._src.connect(self._src_broker.host, self._src_broker.port, keepalive=30)
            self._src.loop_start()
        self._client.connect(self.host, self.port, keepalive=30)
        print(f"shelly bridge: site={self.site} "
              f"devices={[d.device_id for d in self.devices]} "
              f"source={self._src_broker.host}:{self._src_broker.port} "
              f"canonical={self.host}:{self.port}")
        self._client.loop_forever()

    def _subscribe_source(self, client) -> None:  # noqa: ANN001
        for d in self.devices:
            client.subscribe(f"{d.topic}/status/#", qos=1)
            client.subscribe(f"{d.topic}/events/rpc", qos=1)
            client.subscribe(f"{d.topic}/online", qos=1)
        client.subscribe(f"{self.rpc_src}/rpc", qos=1)     # where our RPC replies land

    def _on_src_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        self._subscribe_source(client)

    def _on_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        for d in self.devices:
            self._publish_meta(d)
            if d.relay:
                channel = d.channel_for(0, "")
                client.subscribe(f"{self._base(d)}/{channel}/device.relay/cmd", qos=1)
        if self._src is client:
            self._subscribe_source(client)

    # ---- message routing ----
    def _on_message(self, client, userdata, msg):  # noqa: ANN001
        topic = msg.topic
        try:
            raw = msg.payload.decode()
        except UnicodeDecodeError:
            return

        if topic == f"{self.rpc_src}/rpc":
            self._on_rpc_reply(raw)
            return
        if topic.endswith("/cmd"):
            self._on_command(topic, raw)
            return

        prefix, _, rest = topic.rpartition("/")
        device = self._by_topic.get(prefix) or self._by_topic.get(topic.split("/")[0])
        if device is None:
            # `<prefix>/status/<component>` puts the component last, so walk back one level
            head = topic.rsplit("/status/", 1)[0]
            device = self._by_topic.get(head)
            if device is None:
                return

        if topic.endswith("/online"):
            self._client.publish(f"{self._base(device)}/$online",
                                 "true" if raw.strip() == "true" else "false",
                                 qos=1, retain=True)
            return

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return

        if topic.endswith("/events/rpc"):
            # NotifyStatus carries the changed components under params, alongside a ts
            if payload.get("method") not in ("NotifyStatus", "NotifyFullStatus"):
                return
            for component, body in (payload.get("params") or {}).items():
                if isinstance(body, dict):
                    self.handle_component(device, component, body)
            return

        if "/status/" in topic:
            self.handle_component(device, topic.rsplit("/status/", 1)[1], payload)

    # ---- writes ----
    def _on_command(self, topic: str, raw: str) -> None:
        parts = topic.split("/")
        device_id, channel, metric = parts[2], parts[3], parts[4]
        device = next((d for d in self.devices if d.device_id == device_id), None)
        if device is None or not device.relay or metric != "device.relay":
            return
        try:
            value, meta = schema.parse_command(json.loads(raw))
        except (json.JSONDecodeError, schema.SchemaError):
            return

        comp_index = next((i for i, c in device.channels.items() if c == channel), 0)
        self._rpc_id += 1
        self._pending[self._rpc_id] = (device, metric, channel, meta.get("id"))
        self._src.publish(f"{device.topic}/rpc", json.dumps({
            "id": self._rpc_id, "src": self.rpc_src, "method": "Switch.Set",
            "params": {"id": comp_index, "on": value in (True, "on", 1)},
        }), qos=1)
        # No optimistic echo: the confirmed state arrives in the device's next status
        # notification, and the RPC reply below becomes the canonical ack.

    def _on_rpc_reply(self, raw: str) -> None:
        try:
            reply = json.loads(raw)
        except json.JSONDecodeError:
            return
        pending = self._pending.pop(reply.get("id"), None)
        if pending is None:
            return
        device, metric, channel, cid = pending
        if cid is None:
            return                                        # a v1.0 bare-scalar command
        error = reply.get("error")
        ack = (schema.build_ack(cid, False, err="device_error") if error
               else schema.build_ack(cid, True))
        self._client.publish(f"{self._base(device)}/{channel}/{metric}/ack",
                             json.dumps(ack), qos=1)


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CONFIG
    ShellyBridge(path).run()


if __name__ == "__main__":
    main()
