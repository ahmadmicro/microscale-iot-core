"""Microscale LoRa link bridge (docs/lora-link.md, docs/radios.md §5a): LoRa nodes -> canonical topics.

Runs on the hub with the hub's key. A LoRa modem (an ESP32 + SX1262 running
firmware/arduino/MicroscaleLoRa/examples/Modem, on USB serial) hands it every frame it hears;
the bridge checks each frame's MIC with that node's key, refuses replays, publishes the
readings on canonical topics and answers in the node's receive window with any commands
waiting for it (class A: a sleeping node is never woken).

    python adapters/lora_bridge.py lora_bridge.yaml                     # run
    python adapters/lora_bridge.py lora_bridge.yaml add-node --model forge-weather \\
        --channels main,dht22,relay_1 --name "Weather mast"            # new node + its key

Config:

    hub: { api: https://iot.microscale.net/api, key_file: /etc/microscale/hub.key }
    broker: { url: wss://iot.microscale.net/mqtt }
    radio: { port: /dev/ttyACM0, band: 868 }   # the modem; band 433 for Ra-01 nodes (10 mW)
    nodes_file: /var/lib/microscale/lora-nodes.yaml    # node ids + keys: keep it mode 600
    state_file: /var/lib/microscale/lora-state.json    # frame counters

The Zigbee bridge may run beside this one on the same hub key; this bridge uses its own MQTT
client id and leaves the hub's own $meta and $online to that bridge (or to the hub image).
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, "sdk")

import yaml  # noqa: E402

from iotcore import lora, schema  # noqa: E402
from iotcore.broker import connect_kwargs, make_client  # noqa: E402
from iotcore.hub import HubSession  # noqa: E402

MAX_TRIES = 3            # downlinks a command gets before it is acked as unreachable
SAVE_EVERY_S = 30.0


@dataclass
class Node:
    node_id: int
    keys: lora.NodeKeys
    model: str = "microscale.lora-node"
    name: str | None = None
    channels: list[str] = field(default_factory=lambda: ["main"])
    up_seq: int = -1
    down_seq: int = 0
    seen: set[tuple[str, str]] = field(default_factory=set)
    # (channel index, metric id) -> [value on air, cmd id or None, tries]
    pending: dict[tuple[int, int], list] = field(default_factory=dict)

    @property
    def address(self) -> str:
        return lora.child_address(self.node_id)

    @property
    def child(self) -> str:
        return "lora-" + f"{self.node_id:08x}"[-6:]       # historian/provision.child_id

    def channel_name(self, i: int) -> str:
        return self.channels[i] if i < len(self.channels) else f"ch{i}"


class SerialModem:
    """The LoRa modem on USB serial: one JSON object per line each way.

    modem -> hub  {"rx": "<hex>", "rssi": -87, "snr": 7.5, "t": <modem µs at the end of rx>}
    hub -> modem  {"cfg": {"f": 868100000, "sf": 9, "bw": 125000, "sw": 18}}
                  {"tx": "<hex>", "f": 869525000, "sf": 9, "bw": 125000, "p": 14, "at": <modem µs>}
    """

    def __init__(self, port: str, baud: int = 115200):
        import serial  # pyserial: only the real hub needs it
        self._s = serial.Serial(port, baud, timeout=1)
        self._lock = threading.Lock()

    def start(self, on_frame: Callable[[bytes, float, float, int], None], up: lora.RadioParams) -> None:
        self._write({"cfg": {"f": up.freq_hz, "sf": up.sf, "bw": up.bw_hz, "sw": 0x12}})

        def loop() -> None:
            while True:
                line = self._s.readline()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue            # the modem's own boot chatter
                if "rx" in msg:
                    on_frame(bytes.fromhex(msg["rx"]), float(msg.get("rssi", 0)),
                             float(msg.get("snr", 0)), int(msg.get("t", 0)))
                elif msg.get("err"):
                    print(f"lora modem: {msg['err']}")
        threading.Thread(target=loop, daemon=True).start()

    def send(self, raw: bytes, params: lora.RadioParams, at_us: int) -> None:
        self._write({"tx": raw.hex(), "f": params.freq_hz, "sf": params.sf, "bw": params.bw_hz,
                     "p": params.power_dbm, "at": at_us})

    def _write(self, obj: dict) -> None:
        with self._lock:
            self._s.write((json.dumps(obj) + "\n").encode())


# ---- the nodes file ----
def load_nodes(path: Path) -> dict[int, Node]:
    if not path.exists():
        return {}
    doc = yaml.safe_load(path.read_text()) or {}
    out = {}
    for hid, row in (doc.get("nodes") or {}).items():
        nid = int(str(hid), 16)
        out[nid] = Node(nid, lora.NodeKeys.from_root(bytes.fromhex(row["key"])),
                        model=row.get("model") or "microscale.lora-node", name=row.get("name"),
                        channels=list(row.get("channels") or ["main"]))
    return out


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, path)


def add_node(path: Path, *, model: str, channels: list[str], name: str | None) -> tuple[int, bytes]:
    """A new node id and root key, written to the nodes file (mode 600). The id's last six hex
    digits are its device id (lora-xxxxxx), so they must not clash with another node's."""
    doc = (yaml.safe_load(path.read_text()) if path.exists() else None) or {}
    nodes = doc.setdefault("nodes", {})
    taken = {str(h)[-6:] for h in nodes}
    while True:
        nid = secrets.randbits(32)
        if f"{nid:08x}"[-6:] not in taken and nid not in (0, 0xFFFFFFFF):
            break
    key = secrets.token_bytes(16)
    nodes[f"{nid:08x}"] = {"key": key.hex(), "model": model, "channels": channels,
                           **({"name": name} if name else {})}
    _write_private(path, yaml.safe_dump(doc, sort_keys=False))
    return nid, key


def firmware_block(nid: int, key: bytes, channels: list[str]) -> str:
    return "\n".join([
        f"#define MS_LORA_NODE_ID 0x{nid:08x}UL",
        "#define MS_LORA_KEY { " + ", ".join(f"0x{b:02x}" for b in key) + " }",
        "// channels: " + ", ".join(f"{i} = {c}" for i, c in enumerate(channels)),
    ])


class LoraBridge:
    def __init__(self, config_path: Path, *, http=None, radio=None,  # noqa: ANN001 — tests inject
                 clock: Callable[[], float] = time.time):
        cfg = yaml.safe_load(config_path.read_text())
        self._clock = clock
        self._lock = threading.RLock()
        hub = cfg.get("hub") or {}
        key = hub.get("key") or os.environ.get("HUB_KEY") or (
            Path(hub["key_file"]).read_text() if hub.get("key_file") else "")
        if not key.strip():
            raise SystemExit("the LoRa bridge needs a hub key: hub.key, hub.key_file or HUB_KEY")
        self.hub = HubSession(hub["api"], key, http=http)
        self.hub.login()
        self.site, self.hub_id = self.hub.site, self.hub.hub

        base = config_path.parent
        self.nodes_file = base / cfg.get("nodes_file", "lora-nodes.yaml")
        self.state_file = base / cfg.get("state_file", "lora-state.json")
        self.nodes = load_nodes(self.nodes_file)
        self._load_state()
        self._dirty, self._saved_at = False, 0.0
        self._announced: set[int] = set()
        r = cfg.get("radio") or {}
        band = int(r.get("band", 868))
        if band not in lora.BANDS:
            raise SystemExit(f"radio.band must be one of {sorted(lora.BANDS)}")
        up, down = lora.BANDS[band]
        self.band = band
        self.up = lora.RadioParams(freq_hz=up.freq_hz, sf=int(r.get("sf", up.sf)), power_dbm=up.power_dbm)
        self.down = lora.RadioParams(freq_hz=down.freq_hz, sf=self.up.sf, power_dbm=down.power_dbm)
        self.duty = lora.DutyCycle()
        self.radio = radio or SerialModem(r["port"], int(r.get("baud", 115200)))

        b = cfg.get("broker") or {}
        self._broker = connect_kwargs(b.get("url"), b.get("host", "localhost"), int(b.get("port", 1883)))
        self._client = make_client(f"{self.site}.{self.hub_id}.lora", self._broker,
                                   username=self.hub.username, password=self.hub.token)
        self.hub.token_changed()
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        self._mseq: dict[tuple[str, str, str], int] = {}

    # ---- state ----
    def _load_state(self) -> None:
        if not self.state_file.exists():
            return
        st = json.loads(self.state_file.read_text())
        for hid, row in st.items():
            n = self.nodes.get(int(hid, 16))
            if n:
                n.up_seq, n.down_seq = int(row.get("up", -1)), int(row.get("down", 0))

    def _save_state(self, force: bool = False) -> None:
        now = self._clock()
        if not (self._dirty and (force or now - self._saved_at >= SAVE_EVERY_S)):
            return
        with self._lock:
            st = {f"{n.node_id:08x}": {"up": n.up_seq, "down": n.down_seq} for n in self.nodes.values()}
        _write_private(self.state_file, json.dumps(st))
        self._dirty, self._saved_at = False, now

    def _by_child(self, child: str) -> Node | None:
        return next((n for n in self.nodes.values() if n.child == child), None)

    # ---- run ----
    def start(self) -> None:
        self._client.connect(self._broker.host, self._broker.port, keepalive=30)
        self._client.loop_start()
        self.radio.start(self.on_frame, self.up)
        print(f"lora bridge: site={self.site} hub={self.hub_id} nodes={[n.child for n in self.nodes.values()]} "
              f"uplink {self.up.freq_hz / 1e6:.1f} MHz SF{self.up.sf}")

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
        for n in list(self.nodes.values()):
            if not self.hub.covers(n.child):
                try:
                    self.hub.register("lora", n.address, child=n.child, model=n.model, name=n.name)
                except Exception as e:  # noqa: BLE001 — the API down: next tick
                    print(f"hub: could not register {n.child}: {e}")
        if self.hub.token_changed():
            # same dance as the Zigbee bridge: the broker reads the children from the token
            self._client.loop_stop()
            self._client.username_pw_set(self.hub.username, self.hub.token)
            try:
                self._client.reconnect()
            except OSError as e:
                print(f"hub: reconnect failed ({e}); the network loop keeps trying")
            self._client.loop_start()
        for n in list(self.nodes.values()):
            if self.hub.covers(n.child) and n.node_id not in self._announced:
                self._announce(n)
        self._save_state()

    # ---- canonical side ----
    def _base(self, n: Node) -> str:
        return f"ms/{self.site}/{n.child}"

    def _descriptor(self, n: Node) -> dict[str, Any]:
        chans = []
        for i, ch in enumerate(n.channels):
            pts = sorted(m for c, m in n.seen if c == ch)
            if i == 0:
                pts = sorted(set(pts) | {"device.rssi"})
            chans.append({"id": ch, "points": pts})
        extra = sorted({c for c, _ in n.seen} - set(n.channels))
        chans += [{"id": c, "points": sorted(m for cc, m in n.seen if cc == c)} for c in extra]
        desc = {"schema_version": schema.SCHEMA_VERSION, "device_id": n.child, "site": self.site,
                "model": n.model, "adapter": "lora_bridge@0.1", "online": True, "name": n.name,
                "via": self.hub_id, "radio": "lora", "address": n.address, "channels": chans}
        return {k: v for k, v in desc.items() if v is not None}

    def _announce(self, n: Node) -> None:
        self._client.publish(f"{self._base(n)}/$meta", json.dumps(self._descriptor(n)), qos=1, retain=True)
        # every command for the node, so one it can't take is refused with an ack, not ignored
        self._client.subscribe(f"{self._base(n)}/+/+/cmd", qos=1)
        self._announced.add(n.node_id)

    def _on_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        with self._lock:
            nodes = [n for n in self.nodes.values() if self.hub.covers(n.child)]
        self._announced.clear()
        for n in nodes:
            self._announce(n)

    def _publish(self, n: Node, channel: str, metric: str, value: Any, *, cid: str | None = None) -> None:
        if (channel, metric) not in n.seen and metric != "device.rssi":
            n.seen.add((channel, metric))
            self._client.publish(f"{self._base(n)}/$meta", json.dumps(self._descriptor(n)), qos=1, retain=True)
        key = (n.child, channel, metric)
        self._mseq[key] = self._mseq.get(key, 0) + 1
        env = schema.build_envelope(metric, value, seq=self._mseq[key], cid=cid)
        self._client.publish(f"{self._base(n)}/{channel}/{metric}", json.dumps(env), qos=1, retain=True)

    # ---- radio side ----
    def on_frame(self, raw: bytes, rssi: float, snr: float, t_us: int) -> None:
        try:
            ftype, nid, seq = lora.peek(raw)
        except lora.FrameError:
            return                          # someone else's LoRa traffic
        with self._lock:
            n = self.nodes.get(nid)
        if n is None or ftype != lora.UP:
            return
        try:
            f = lora.decode(raw, lambda _: n.keys)
        except lora.FrameError as e:
            print(f"lora: {e}")
            return
        with self._lock:
            if f.seq <= n.up_seq:
                print(f"lora: {n.child} frame {f.seq} is a replay (last {n.up_seq}); dropped")
                return
            n.up_seq, self._dirty = f.seq, True
        if not self.hub.covers(n.child):
            return                          # not registered yet: its token can't publish it
        for r in f.readings:
            metric = r.metric
            if metric is None:
                print(f"lora: {n.child} sent metric id {r.metric_id}, unknown to this hub")
                continue
            try:
                value = lora.from_wire(metric, r.value)
            except lora.FrameError as e:
                print(f"lora: {n.child}: {e}")
                continue
            cid = self._confirm(n, r)
            self._publish(n, n.channel_name(r.channel), metric, value, cid=cid)
        self._publish(n, "main", "device.rssi", rssi)
        if f.listening:
            self._answer(n, t_us)

    def _confirm(self, n: Node, r: lora.Reading) -> str | None:
        """The node now reports the commanded value: ack the command."""
        with self._lock:
            p = n.pending.get((r.channel, r.metric_id))
            if p is None or abs(p[0] - r.value) > 1e-3:
                return None
            del n.pending[(r.channel, r.metric_id)]
        if p[1]:
            self._client.publish(f"{self._base(n)}/{n.channel_name(r.channel)}/{r.metric}/ack",
                                 json.dumps(schema.build_ack(p[1], True)), qos=1)
        return p[1]

    def _answer(self, n: Node, t_us: int) -> None:
        with self._lock:
            if not n.pending:
                return
            items = list(n.pending.items())[: lora.MAX_READINGS]
            n.down_seq += 1
            self._dirty = True
            readings = [lora.Reading(mid, ch, p[0]) for (ch, mid), p in items]
            raw = lora.encode(lora.DOWN, n.node_id, n.down_seq, n.keys, readings,
                              flags=lora.F_MORE if len(n.pending) > len(items) else 0)
        now = self._clock()
        if not self.duty.may_send(self.down.freq_hz, now):
            print(f"lora: downlink band busy for {self.duty.wait_s(self.down.freq_hz, now):.0f} s; "
                  f"{n.child}'s commands wait for its next frame")
            return
        self.radio.send(raw, self.down, t_us + int(lora.RX_DELAY_S * 1e6))
        self.duty.sent(self.down.freq_hz, now + lora.RX_DELAY_S, self.down.airtime_s(len(raw)))
        dropped = []
        with self._lock:
            for key, _ in items:
                p = n.pending.get(key)
                if p is None:
                    continue
                p[2] += 1
                if p[2] >= MAX_TRIES:
                    dropped.append((key, p))
                    del n.pending[key]
        for (ch, mid), p in dropped:
            if p[1]:
                self._client.publish(f"{self._base(n)}/{n.channel_name(ch)}/{lora.METRIC_OF[mid]}/ack",
                                     json.dumps(schema.build_ack(p[1], False, err="unreachable")), qos=1)

    # ---- commands ----
    def _on_message(self, client, userdata, msg):  # noqa: ANN001
        parts = msg.topic.split("/")
        if len(parts) != 6 or parts[0] != "ms" or parts[5] != "cmd":
            return
        n = self._by_child(parts[2])
        if n is None:
            return
        channel, metric = parts[3], parts[4]
        try:
            payload = json.loads(msg.payload)
        except ValueError:
            payload = msg.payload.decode(errors="replace").strip()
        if metric == "device.name" and channel == "main":
            self._rename(n, payload)
            return
        try:
            value, meta = schema.parse_command(payload)
        except schema.SchemaError:
            return
        cid = meta.get("id")
        err = None
        if channel not in n.channels:
            err = "not_writable"
        elif not schema.is_metric(metric) or not schema.is_writable(metric) or metric not in lora.ID_OF:
            err = "not_writable"
        else:
            try:
                schema._check_commanded_value(metric, value)
                wire = lora.to_wire(metric, value)
            except (schema.SchemaError, lora.FrameError):
                err = "out_of_range"
        if err:
            if cid:
                client.publish(f"{self._base(n)}/{channel}/{metric}/ack",
                               json.dumps(schema.build_ack(cid, False, err=err)), qos=1)
            return
        with self._lock:
            # the newest command for a point replaces an older one still waiting
            n.pending[(n.channels.index(channel), lora.ID_OF[metric])] = [wire, cid, 0]

    def _rename(self, n: Node, payload: Any) -> None:
        value = payload.get("v") if isinstance(payload, dict) else payload
        name = " ".join(str(value or "").split())
        if not 0 < len(name) <= 40 or any(c in name for c in "/+#"):
            return
        n.name = name
        doc = yaml.safe_load(self.nodes_file.read_text()) or {}
        row = (doc.get("nodes") or {}).get(f"{n.node_id:08x}")
        if row is not None:
            row["name"] = name
            _write_private(self.nodes_file, yaml.safe_dump(doc, sort_keys=False))
        self._client.publish(f"{self._base(n)}/$meta", json.dumps(self._descriptor(n)), qos=1, retain=True)
        try:
            self.hub.register("lora", n.address, child=n.child, name=name)
        except Exception as e:  # noqa: BLE001
            print(f"hub: could not save the name of {n.child}: {e}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Microscale LoRa link bridge")
    ap.add_argument("config", type=Path)
    sub = ap.add_subparsers(dest="cmd")
    add = sub.add_parser("add-node", help="make a node id and key; prints the lines for its sketch")
    add.add_argument("--model", default="microscale.lora-node")
    add.add_argument("--channels", default="main", help="comma-separated channel names, index order")
    add.add_argument("--name")
    args = ap.parse_args()
    if args.cmd == "add-node":
        cfg = yaml.safe_load(args.config.read_text())
        path = args.config.parent / cfg.get("nodes_file", "lora-nodes.yaml")
        chans = [c.strip() for c in args.channels.split(",") if c.strip()] or ["main"]
        nid, key = add_node(path, model=args.model, channels=chans, name=args.name)
        print(firmware_block(nid, key, chans))
        print(f"// device id on the hub: lora-{nid:08x}"[:-8] + f"{nid:08x}"[-6:])
        return
    LoraBridge(args.config).run()


if __name__ == "__main__":
    main()
