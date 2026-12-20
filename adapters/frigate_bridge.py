"""
Frigate bridge — path B in docs/device-integration.md, for every IP camera at once.

Cameras are not integrated one brand at a time. Every camera that passes the gate in
catalog/_class.cameras.yaml (RTSP + ONVIF, no vendor cloud) goes into Frigate on the edge
host; Frigate records it, runs object detection, and publishes what it sees on
`frigate/...`. This bridge maps those topics to canonical `ms/<site>/<device>/<channel>/<metric>`
envelopes, so a camera is a config row — no per-camera code.

    python -m adapters.frigate_bridge                     # uses adapters/frigate_bridge.yaml
    python -m adapters.frigate_bridge path/to/config.yaml

What maps to what:

    frigate/<camera>/<label>             count -> `objects` map (person -> environment.occupancy)
    frigate/<zone>/<label>               count -> same metric, on the zone's channel
    frigate/<camera>/motion              ON/OFF -> security.motion
    frigate/<camera>/recordings/state    ON/OFF -> security.recording
    frigate/<camera>/audio/<label>       ON/OFF -> security.sound (`sounds` map; most urgent wins)
    frigate/<camera>/audio/transcription text -> security.transcript, ONLY with `transcription: true`
    frigate/<camera>/status/<role>       any role "online" -> $online (Frigate 0.18+)
    frigate/stats                        camera_fps > 0 -> $online (older Frigate)
    frigate/available                    not "online" -> every camera $online false

Read-only: nothing is written back to Frigate. Video never passes through MQTT — live view
and recordings are served by Frigate's own go2rtc/HTTP API, not by the canonical contract.
What was SAID is a per-camera decision: Frigate's transcripts stay on site (searchable in
Frigate) unless that camera's row sets `transcription: true`, which forwards them as
security.transcript — never retained on the broker, so a late subscriber does not receive
the last thing someone said.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# allow running from the repo root with the sdk on the path
sys.path.insert(0, "sdk")

import yaml  # noqa: E402

from iotcore import schema  # noqa: E402
from iotcore.broker import connect_kwargs, make_client  # noqa: E402

DEFAULT_CONFIG = Path(__file__).with_name("frigate_bridge.yaml")

# Frigate label -> canonical metric. Several labels may share a metric; their counts are
# summed per channel (a car and a motorcycle in view is two vehicles). Overridable in config.
DEFAULT_OBJECTS: dict[str, str] = {
    "person": "environment.occupancy",
    "car": "security.vehicles",
    "motorcycle": "security.vehicles",
    "bus": "security.vehicles",
    "truck": "security.vehicles",
}

# Frigate audio label -> security.sound category. Frigate's model knows hundreds of labels;
# a site listens for a few (frigate config `audio.listen`) and this folds them into the
# contract's fixed categories. Overridable in config.
DEFAULT_SOUNDS: dict[str, str] = {
    "fire_alarm": "alarm", "smoke_detector": "alarm", "siren": "alarm", "car_alarm": "alarm",
    "gunshot": "gunshot",
    "shatter": "glass_break", "breaking": "glass_break", "glass": "glass_break",
    "yell": "shouting",
    "speech": "speech",
    "bark": "animal",
}

# audio/<x> topics that are not sound labels (transcription is handled on its own, below)
_NOT_SOUNDS = {"all", "dBFS", "rms", "state", "set", "transcription"}

TRANSCRIPT_MAX = 2000         # characters; a runaway transcript must not become a huge reading

# Two-level camera topics that are not object labels. `all` is Frigate's own total across
# labels — summing it with the per-label counts would double every object.
_NOT_LABELS = {"motion", "all", "review_status"}


class Camera:
    def __init__(self, device_id: str, cfg: dict[str, Any]):
        self.device_id = device_id
        self.name = str(cfg["name"])                     # Frigate camera name
        self.model = str(cfg.get("model", "camera.generic"))
        self.area = cfg.get("area")
        # Frigate zone -> canonical channel. Zone topics carry no camera name, so this map
        # is the only thing that ties a zone's counts back to the device that sees it.
        self.zones: dict[str, str] = {str(z): str(ch) for z, ch in (cfg.get("zones") or {}).items()}
        self.online: bool | None = None
        self.status: dict[str, str] = {}                 # role -> online/offline/disabled
        self.sounds_on: set[str] = set()                 # Frigate audio labels heard now
        self.audio = bool(cfg.get("audio", False))       # camera has a mic + audio detection
        # forward what was said to the canonical side — off unless the client agreed to it
        self.transcription = bool(cfg.get("transcription", False))


class FrigateBridge:
    def __init__(self, config_path: Path):
        cfg = yaml.safe_load(config_path.read_text())
        self.site: str = cfg["site"]
        self.base: str = cfg.get("frigate_base", "frigate")
        self.objects: dict[str, str] = dict(cfg.get("objects") or DEFAULT_OBJECTS)
        self.sounds: dict[str, str] = dict(cfg.get("sounds") or DEFAULT_SOUNDS)
        # registry order IS urgency order: "none" first, then most urgent
        self._urgency = schema.enum_values("security.sound") or []
        for category in self.sounds.values():
            if category not in self._urgency:
                raise schema.SchemaError(f"sounds maps to unknown category {category!r}")
        for metric in self.objects.values():
            if not schema.is_metric(metric):
                raise schema.SchemaError(f"objects maps to unknown metric {metric!r}")
        self.cameras = [Camera(did, ccfg) for did, ccfg in cfg["cameras"].items()]
        self._by_name = {c.name: c for c in self.cameras}
        # every topic segment that can carry counts: camera names on `main`, zones on theirs
        self._count_scope: dict[str, tuple[Camera, str]] = {c.name: (c, "main") for c in self.cameras}
        for c in self.cameras:
            for zone, channel in c.zones.items():
                self._count_scope[zone] = (c, channel)
        self._counts: dict[tuple[str, str, str], int] = {}   # (device, channel, label) -> n
        self._seq: dict[tuple[str, str, str], int] = {}

        # `broker` is where CANONICAL envelopes go; `source_broker` is the edge broker Frigate
        # publishes on. Keep them apart in production: Frigate also publishes JPEG snapshots
        # on frigate/#, which have no business crossing a metered 4G link to the cloud.
        broker = cfg.get("broker", {})
        self._broker = connect_kwargs(broker.get("url"), broker.get("host", "localhost"),
                                      int(broker.get("port", 1883)))
        self._client = make_client(f"{self.site}.frigate-bridge", self._broker,
                                   username=broker.get("username"),
                                   password=broker.get("password"))
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message

        # additional canonical destinations — the site's own broker, so a local dashboard
        # keeps working while the cloud link is down
        self._extra: list = []
        for i, extra in enumerate(cfg.get("also_publish") or []):
            eb = connect_kwargs(extra.get("url"), extra.get("host", "localhost"),
                                int(extra.get("port", 1883)))
            ec = make_client(f"{self.site}.frigate-bridge-{i}", eb,
                             username=extra.get("username"), password=extra.get("password"))
            ec.on_connect = self._on_connect
            self._extra.append((ec, eb))

        src = cfg.get("source_broker")
        if src:
            self._src_broker = connect_kwargs(src.get("url"), src.get("host", "localhost"),
                                              int(src.get("port", 1883)))
            self._src = make_client(f"{self.site}.frigate-bridge-src", self._src_broker,
                                    username=src.get("username"), password=src.get("password"))
            self._src.on_connect = self._on_src_connect
            self._src.on_message = self._on_message
        else:
            self._src_broker = self._broker
            self._src = self._client

    # ---- canonical side ----
    def _base(self, c: Camera) -> str:
        return f"ms/{self.site}/{c.device_id}"

    def _canonical_clients(self):
        return [self._client, *(c for c, _ in self._extra)]

    def _publish_reading(self, c: Camera, metric: str, value: Any, *,
                         channel: str = "main", retain: bool = True) -> None:
        key = (c.device_id, channel, metric)
        self._seq[key] = self._seq.get(key, 0) + 1
        payload = json.dumps(schema.build_envelope(metric, value, seq=self._seq[key]))
        for client in self._canonical_clients():
            client.publish(f"{self._base(c)}/{channel}/{metric}", payload, qos=1, retain=retain)

    def _publish_online(self, c: Camera, online: bool) -> None:
        if c.online is online:           # stats arrive every minute; only publish a change
            return
        c.online = online
        for client in self._canonical_clients():
            client.publish(f"{self._base(c)}/$online", "true" if online else "false",
                           qos=1, retain=True)

    def _descriptor(self, c: Camera) -> dict[str, Any]:
        counted = sorted(set(self.objects.values()))
        main = counted + ["security.motion", "security.recording"]
        if c.audio:
            main.append("security.sound")
        if c.audio and c.transcription:
            main.append("security.transcript")
        channels = [{"id": "main", "points": main}]
        channels += [{"id": ch, "label": zone, "points": counted} for zone, ch in c.zones.items()]
        desc = {
            "schema_version": schema.SCHEMA_VERSION,
            "device_id": c.device_id,
            "site": self.site,
            "area": c.area,
            "model": c.model,
            "adapter": "frigate_bridge@0.1",
            "channels": channels,
        }
        return {k: v for k, v in desc.items() if v is not None}

    # ---- lifecycle ----
    def run(self) -> None:
        for client, broker in self._extra:
            client.connect(broker.host, broker.port, keepalive=30)
            client.loop_start()
        if self._src is not self._client:
            self._src.connect(self._src_broker.host, self._src_broker.port, keepalive=30)
            self._src.loop_start()
        self._client.connect(self._broker.host, self._broker.port, keepalive=30)
        print(f"frigate bridge: site={self.site} cameras={[c.device_id for c in self.cameras]} "
              f"source={self._src_broker.host}:{self._src_broker.port} "
              f"canonical={self._broker.host}:{self._broker.port}")
        self._client.loop_forever()

    def _subscribe_source(self, client) -> None:  # noqa: ANN001
        client.subscribe(f"{self.base}/available", qos=1)
        client.subscribe(f"{self.base}/stats", qos=0)
        # exact two-level subscriptions: frigate/<cam>/<label>/snapshot (a JPEG) and the other
        # deeper topics never reach the bridge
        for scope in self._count_scope:
            client.subscribe(f"{self.base}/{scope}/+", qos=1)
        for c in self.cameras:
            client.subscribe(f"{self.base}/{c.name}/recordings/state", qos=1)
            client.subscribe(f"{self.base}/{c.name}/status/+", qos=1)
            if c.audio:
                client.subscribe(f"{self.base}/{c.name}/audio/+", qos=1)

    def _on_src_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        self._subscribe_source(client)

    def _on_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        for c in self.cameras:
            client.publish(f"{self._base(c)}/$meta", json.dumps(self._descriptor(c)),
                           qos=1, retain=True)
        if self._src is client:          # single-broker mode: this client reads Frigate too
            self._subscribe_source(client)

    # ---- message routing ----
    def _on_message(self, client, userdata, msg):  # noqa: ANN001
        payload = msg.payload.decode(errors="replace").strip()
        rel = msg.topic[len(self.base) + 1:]
        if rel == "available":
            if payload.lower() != "online":
                # Frigate down means no camera is being watched or recorded — say so, rather
                # than leave every camera looking healthy on its last retained $online
                for c in self.cameras:
                    self._publish_online(c, False)
            return
        if rel == "stats":
            self._handle_stats(payload)
            return
        parts = rel.split("/")
        if len(parts) == 3 and parts[1:] == ["recordings", "state"]:
            c = self._by_name.get(parts[0])
            if c is not None:
                self._publish_reading(c, "security.recording", payload.upper() == "ON")
            return
        if len(parts) == 3 and parts[1] == "audio":
            c = self._by_name.get(parts[0])
            if c is not None and c.audio:
                if parts[2] == "transcription":
                    if c.transcription and payload:
                        self._publish_reading(c, "security.transcript",
                                              payload[:TRANSCRIPT_MAX], retain=False)
                else:
                    self._handle_sound(c, parts[2], payload)
            return
        if len(parts) == 3 and parts[1] == "status":
            c = self._by_name.get(parts[0])
            if c is not None:
                # one status per role (detect/record/audio); a camera with any role still
                # receiving frames is online — all disabled is as unwatched as all offline
                c.status[parts[2]] = payload.lower()
                self._publish_online(c, "online" in c.status.values())
            return
        if len(parts) != 2:
            return
        scope, leaf = parts
        if leaf == "motion":
            c = self._by_name.get(scope)
            if c is not None:
                self._publish_reading(c, "security.motion", payload.upper() == "ON")
        elif leaf not in _NOT_LABELS and scope in self._count_scope:
            self._handle_count(scope, leaf, payload)

    def _handle_stats(self, payload: str) -> None:
        try:
            cams = json.loads(payload).get("cameras", {})
        except (json.JSONDecodeError, AttributeError):
            return
        for c in self.cameras:
            stats = cams.get(c.name)
            if isinstance(stats, dict):
                # camera_fps is frames actually arriving from the camera; a stream that has
                # dropped reads 0 while Frigate itself stays up
                self._publish_online(c, float(stats.get("camera_fps") or 0) > 0)

    def _handle_sound(self, c: Camera, label: str, payload: str) -> None:
        if label in _NOT_SOUNDS or label not in self.sounds:
            return
        before = self._loudest(c)
        if payload.upper() == "ON":
            c.sounds_on.add(label)
        else:
            c.sounds_on.discard(label)
        now = self._loudest(c)
        if now != before:     # Frigate repeats ON while a sound continues; publish changes only
            self._publish_reading(c, "security.sound", now)

    def _loudest(self, c: Camera) -> str:
        heard = {self.sounds[label] for label in c.sounds_on}
        return next((cat for cat in self._urgency[1:] if cat in heard), "none")

    def _handle_count(self, scope: str, label: str, payload: str) -> None:
        metric = self.objects.get(label)
        if metric is None:
            return
        try:
            n = int(payload)
        except ValueError:
            return
        c, channel = self._count_scope[scope]
        self._counts[(c.device_id, channel, label)] = n
        total = sum(v for (dev, ch, lbl), v in self._counts.items()
                    if dev == c.device_id and ch == channel and self.objects.get(lbl) == metric)
        self._publish_reading(c, metric, total, channel=channel)


def main() -> None:
    config = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CONFIG
    try:
        FrigateBridge(config).run()
    except KeyboardInterrupt:
        print("\nstopping")


if __name__ == "__main__":
    main()
