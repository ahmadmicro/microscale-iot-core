"""
Adapter base — the reusable heart an adapter author builds on.

Responsibilities handled here (so a device adapter doesn't repeat them):
  - connect to MQTT (LWT clears $online on unexpected drop),
  - publish the retained $meta device descriptor on connect,
  - poll `read()` every `poll_interval`, wrap each value in a canonical envelope, publish RETAINED
    to  ms/<site>/<device>/<channel>/<metric>,
  - subscribe writable points' /cmd topics and dispatch to `on_command`, echoing state back,
  - buffer readings while offline and replay them (in seq order, marked q:stale) on
    reconnect — in memory by default, or on disk when constructed with spool_dir=
    (edge-gateway mode: the buffer survives restarts and power cuts).

An adapter subclass declares its channel/points and implements `read()` (and `on_command` if it has
writable points). That terse authoring experience is the DX harvested from NodeWire — now over
plain MQTT + the canonical schema, with no bespoke broker or protocol.
"""
from __future__ import annotations

import json
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import paho.mqtt.client as mqtt

from . import schema
from .broker import connect_kwargs, make_client


class CommandRefused(Exception):
    """Raised by `on_command` when a write cannot be applied. Produces a negative ack
    carrying the reason, so a controller learns its instruction did NOT land instead of
    inferring success from silence.

        raise CommandRefused("min_off_time", retry_after=187)
    """

    def __init__(self, err: str, *, retry_after: int | None = None):
        super().__init__(err)
        self.err = err
        self.retry_after = retry_after


@dataclass
class Point:
    metric: str
    channel: str = "main"
    source: str | None = None  # per-point override of the device source tag
    medium: str | None = None  # per-point override of the device medium tag (flow.* metrics)
    extra: dict[str, Any] = field(default_factory=dict)  # transport metadata
    # (register=, scale=, type=...) consumed by declarative bases like ModbusAdapter


@dataclass
class Command:
    metric: str
    channel: str = "main"
    handler: Callable[[Any], None] | None = None


def point(metric: str, *, channel: str = "main", source: str | None = None,
          medium: str | None = None, **extra: Any) -> Point:
    """Declare an output point. Extra kwargs (register=, topic=, scale=...) are kept on
    Point.extra for declarative transport adapters (e.g. ModbusAdapter) to consume."""
    if not schema.is_metric(metric):
        raise schema.SchemaError(f"unknown metric {metric!r}")
    return Point(metric=metric, channel=channel, source=source, medium=medium, extra=extra)


def command(metric: str, *, channel: str = "main", **_ignored: Any) -> Command:
    if not schema.is_metric(metric):
        raise schema.SchemaError(f"unknown metric {metric!r}")
    if not schema.is_writable(metric):
        raise schema.SchemaError(f"metric {metric!r} is not writable in the registry")
    return Command(metric=metric, channel=channel)


class Adapter:
    # --- declared by subclasses ---
    model: str = "generic.device"
    poll_interval: float = 5.0
    source: str | None = None
    medium: str | None = None
    accuracy_class: str | None = None
    points: list[Point] = []
    commands: list[Command] = []
    # v1.1 descriptor fields — all optional, omitted from $meta when unset.
    # They are what lets a controller reason about a device instead of just reading it:
    # what it is, what it draws, how critical it is, and what a lost controller should mean.
    role: str | None = None              # load | source | storage | meter | gateway
    rated_power_w: float | None = None
    priority: int | None = None          # 0 (shed first) .. 100 (never)
    failsafe: str | None = None          # on | off | last — state on ttl expiry/controller loss
    fed_by: str | None = None            # upstream breaker/meter device id
    bus: str | None = None               # which site bus this sits on
    constraints: dict[str, dict[str, Any]] = {}   # metric -> actuation limits

    def __init__(self, *, site: str, device_id: str, host: str = "localhost", port: int = 1883,
                 spool_dir: str | None = None,
                 username: str | None = None, password: str | None = None,
                 broker_url: str | None = None):
        """broker_url ("wss://host/mqtt", "mqtts://host", …) supersedes host/port and is how
        an edge gateway reaches a cloud broker without a plaintext MQTT port being opened."""
        self.site = site
        self.device_id = device_id
        self.host = host
        self.port = port
        self._seq: dict[tuple[str, str], int] = {}
        self._buffer: deque[tuple[str, dict[str, Any]]] = deque(maxlen=10000)
        # spool_dir enables DISK-backed store-and-forward (edge-gateway mode): readings
        # taken while offline survive a process restart / power cut and replay on reconnect
        self._spool: Path | None = None
        if spool_dir is not None:
            self._spool = Path(spool_dir) / f"{site}.{device_id}.spool.jsonl"
            self._spool.parent.mkdir(parents=True, exist_ok=True)
        self._connected = False
        self._broker = connect_kwargs(broker_url, host, port)
        self.host, self.port = self._broker.host, self._broker.port
        # EMQX: the device/edge JWT is the MQTT password
        self._client = make_client(f"{site}.{device_id}", self._broker,
                                   username=username, password=password)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._client.will_set(self._topic_meta_online(), payload="false", qos=1, retain=True)

    # ---- topic helpers ----
    def _base(self) -> str:
        return f"ms/{self.site}/{self.device_id}"

    def _topic_point(self, metric: str, channel: str) -> str:
        return f"{self._base()}/{channel}/{metric}"

    def _topic_cmd(self, metric: str, channel: str) -> str:
        return f"{self._base()}/{channel}/{metric}/cmd"

    def _topic_ack(self, metric: str, channel: str) -> str:
        return f"{self._base()}/{channel}/{metric}/ack"

    def _topic_meta(self) -> str:
        return f"{self._base()}/$meta"

    def _topic_meta_online(self) -> str:
        return f"{self._base()}/$online"

    # ---- descriptor ----
    def _channel(self, cid: str, points: list[str]) -> dict[str, Any]:
        """One channel entry, carrying only the constraints for metrics it actually exposes."""
        chan: dict[str, Any] = {"id": cid, "points": points}
        limits = {m: c for m, c in self.constraints.items() if m in points}
        if limits:
            chan["constraints"] = limits
        return chan

    def _descriptor(self) -> dict[str, Any]:
        channels: dict[str, list[str]] = {}
        for item in (*self.points, *self.commands):
            pts = channels.setdefault(item.channel, [])
            if item.metric not in pts:          # a writable point is both a point + a command
                pts.append(item.metric)
        desc = {
            "schema_version": schema.SCHEMA_VERSION,
            "device_id": self.device_id,
            "site": self.site,
            "model": self.model,
            "adapter": f"{self.__class__.__name__.lower()}@0.1",
            "source": self.source,
            "accuracy_class": self.accuracy_class,
            "online": True,
            "role": self.role,
            "rated_power_w": self.rated_power_w,
            "priority": self.priority,
            "failsafe": self.failsafe,
            "fed_by": self.fed_by,
            "bus": self.bus,
            "channels": [self._channel(cid, pts) for cid, pts in channels.items()],
        }
        # unset optionals are OMITTED, not null — the descriptor schema has no null members
        return {k: v for k, v in desc.items() if v is not None}

    # ---- lifecycle ----
    def stop(self) -> None:
        """Ask run() to shut down cleanly. Without this an adapter can only be killed, which
        means no last-will tidy-up on SIGTERM and no way for a test to stop polling."""
        self._stopping = True

    def run(self) -> None:
        """Poll and publish until stopped, SURVIVING transient network failure.

        A dropped TLS socket raises out of publish(). Letting that escape ends the loop for
        good: the adapter stops reporting permanently, and because the spool only fills
        while the adapter is alive and disconnected, store-and-forward never engages either.
        A device simply goes quiet and nothing says so. So a failed tick marks the adapter
        disconnected and continues; paho reconnects underneath, _on_connect republishes the
        descriptor and replays whatever spooled in the meantime.
        """
        self._stopping = False
        self._client.reconnect_delay_set(min_delay=1, max_delay=60)
        try:
            self._client.connect(self.host, self.port, keepalive=30)
        except OSError as e:
            print(f"[{self.device_id}] initial connect failed ({e}); retrying in background")
        self._client.loop_start()
        try:
            while not self._stopping:
                if self._connected:
                    try:
                        self._tick()
                    except Exception as e:                       # noqa: BLE001
                        # Readings taken from here on spool instead, and replay on reconnect.
                        self._connected = False
                        print(f"[{self.device_id}] publish failed ({type(e).__name__}: {e}); "
                              f"buffering until the connection returns")
                time.sleep(self.poll_interval)
        except KeyboardInterrupt:
            pass
        finally:
            self._publish(self._topic_meta_online(), "false", retain=True)
            self._client.loop_stop()
            self._client.disconnect()

    def _on_disconnect(self, client, userdata, rc):  # noqa: ANN001
        """Mark disconnected so readings spool rather than being written to a dead socket."""
        self._connected = False
        if rc != 0:
            print(f"[{self.device_id}] connection lost (rc={rc}); reconnecting")

    def _on_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        self._connected = True
        self._publish(self._topic_meta(), json.dumps(self._descriptor()), retain=True)
        self._publish(self._topic_meta_online(), "true", retain=True)
        for c in self.commands:
            client.subscribe(self._topic_cmd(c.metric, c.channel), qos=1)
        self._replay_buffered()

    def _replay_buffered(self) -> None:
        """Replay disk-spooled then in-memory readings, oldest first, marked q:stale so
        consumers can tell replayed history from live data. The spool is deleted only
        after full replay — a crash mid-replay re-sends (seq lets consumers dedupe)."""
        def send(topic: str, env: dict[str, Any]) -> None:
            env.setdefault("q", "stale")
            self._client.publish(topic, json.dumps(env), qos=1, retain=True)

        if self._spool is not None and self._spool.exists():
            for line in self._spool.read_text().splitlines():
                try:
                    topic, env = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                send(topic, env)
            self._spool.unlink()
        while self._buffer:
            send(*self._buffer.popleft())

    def _on_message(self, client, userdata, msg):  # noqa: ANN001
        """Handle a /cmd. Accepts BOTH command forms: a bare scalar (v1.0) or an envelope
        (v1.1). When the envelope carries an `id`, the outcome is acknowledged on the /ack
        topic and the resulting state is tagged with `cid` — so a controller can tell a
        completed write from a lost one. A bare scalar has no id, so it gets the v1.0
        behaviour it has always had: an optimistic echo and no ack."""
        parts = msg.topic.split("/")
        if parts[-1] != "cmd":
            return
        metric, channel = parts[-2], parts[-3]
        raw = msg.payload.decode(errors="replace").strip()
        if not raw:
            return                      # a cleared retained command, or a stray empty publish
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = raw
        try:
            value, meta = schema.parse_command(payload)
        except schema.SchemaError:
            return
        cid = meta.get("id")

        try:
            self.on_command(metric, value)
            state = self.on_command_state(metric, value)
        except CommandRefused as refusal:
            self._ack(metric, channel, cid, False, err=refusal.err,
                      retry_after=refusal.retry_after)
            return
        except Exception:
            # An adapter bug must not take the MQTT client loop down with it — a dead loop
            # means every OTHER point on this device stops publishing too.
            self._ack(metric, channel, cid, False, err="device_error")
            return
        # echo resulting state back on the point topic (optimistic unless a subclass
        # confirms it by reading the device back in on_command_state)
        self.publish(metric, state, channel=channel, cid=cid)
        self._ack(metric, channel, cid, True, state=state)

    def _ack(self, metric: str, channel: str, cid: str | None, ok: bool, **kw: Any) -> None:
        if cid is None:          # v1.0 command form — nothing to correlate an ack to
            return
        self._publish(self._topic_ack(metric, channel),
                      json.dumps(schema.build_ack(cid, ok, **kw)))

    def _tick(self) -> None:
        # read() may key by metric, or by (metric, channel) for multi-channel devices
        # (e.g. a 3-phase meter with electrical.voltage on L1/L2/L3)
        readings = self.read() or {}
        for p in self.points:
            value = readings.get((p.metric, p.channel), readings.get(p.metric))
            if value is not None:
                self.publish(p.metric, value, channel=p.channel,
                             source=p.source or self.source,
                             medium=p.medium or self.medium)

    # ---- publishing ----
    def publish(self, metric: str, value: Any, *, channel: str = "main",
                source: str | None = None, medium: str | None = None,
                quality: str = "good", cid: str | None = None) -> None:
        key = (channel, metric)
        self._seq[key] = self._seq.get(key, 0) + 1
        env = schema.build_envelope(
            metric, value, quality=quality,
            source=source if source is not None else self.source,
            medium=medium if medium is not None else self.medium,
            seq=self._seq[key], cid=cid,
        )
        topic = self._topic_point(metric, channel)
        if self._connected:
            self._client.publish(topic, json.dumps(env), qos=1, retain=True)
        elif self._spool is not None:
            with self._spool.open("a") as fh:
                fh.write(json.dumps([topic, env]) + "\n")
        else:
            self._buffer.append((topic, env))

    def _publish(self, topic: str, payload: str, retain: bool = False) -> None:
        self._client.publish(topic, payload, qos=1, retain=retain)

    # ---- subclass hooks ----
    def read(self) -> dict[str, Any]:
        """Return {metric: value} in canonical units. Override in a device adapter."""
        raise NotImplementedError

    def on_command(self, metric: str, value: Any) -> None:
        """Handle a write to a writable point. Override if the device has commands."""

    def on_command_state(self, metric: str, value: Any) -> Any:
        """The state to echo back after a command. Default: the commanded value."""
        return value
