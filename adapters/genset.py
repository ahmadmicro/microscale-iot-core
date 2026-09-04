"""
Genset adapter — a generator as a canonical device, with a start command that is guarded.

Two ways a generator gets onto the canonical bus:

  A. A smart controller (SmartGen HGM6xxxNC, Deep Sea DSE) on RS-485. That is a device
     profile, and it is blocked on getting the vendor's MODBUS protocol document — see
     catalog/smartgen-hgm6120.yaml. When it lands, it feeds this adapter instead of the
     dry-contact inputs, and nothing downstream changes.

  B. THIS: the retrofit. Most generators in the field have a basic panel and a remote-start
     terminal pair. A relay closes that pair, a CT measures the output, a tank sender reports
     fuel — all hardware the catalog already covers — and this adapter composes them into one
     canonical genset device. No vendor protocol required.

WHAT THIS ADAPTER IS FOR, beyond plumbing: `genset.command` starts an engine, which is the
most consequential actuator on a site. The guards below are ENGINE-SAFETY guards and they live
here, at the edge, because they must hold even when the thing issuing commands is wrong:

    minimum run time      stopping a diesel a minute after starting wet-stacks it
    cooldown before restart   a starter motor is not a relay
    starts per hour       a controller in a loop must not crank an engine to death
    changeover interlock  never crank while the transfer switch says mains is connected
    fuel floor            a start that cannot complete is worse than no start

Policy guards — quiet hours, a nightly start budget, what a kilowatt-hour of diesel is worth
against the alternatives — are deliberately NOT here. Those belong to the controller's site
policy, not to the engine. This adapter's job is to make sure that whatever the policy decides,
the machine survives it.

    python -m adapters.genset --config adapters/genset.yaml
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import yaml

# allow running from the repo root with the sdk on the path
sys.path.insert(0, "sdk")

from iotcore import CommandRefused, command, point  # noqa: E402
from iotcore.adapter import Adapter  # noqa: E402

RUNNING_STATES = {"running"}


class GensetAdapter(Adapter):
    model = "generic.genset"
    role = "source"
    source = "generator"
    poll_interval = 2.0

    points = [
        point("genset.state", source="generator"),
        point("genset.command", source="generator"),
        point("genset.run_hours", source="generator"),
        point("genset.starts", source="generator"),
        point("genset.load_fraction", source="generator"),
        point("genset.mode", source="generator"),
    ]
    commands = [command("genset.command")]

    def __init__(self, cfg: dict[str, Any], *, state_dir: str | None = None, **kw: Any):
        engine = cfg.get("engine") or {}
        self.rated_w: float = float(engine.get("rated_w", 5000))
        self.min_run_s: float = float(engine.get("min_run_min", 45)) * 60
        self.cooldown_s: float = float(engine.get("cooldown_min", 5)) * 60
        self.max_starts_per_hour: int = int(engine.get("max_starts_per_hour", 4))
        self.crank_timeout_s: float = float(engine.get("crank_timeout_s", 30))
        self.save_every_s: float = float(engine.get("save_every_s", 60))
        self.fuel_floor: float = float(engine.get("fuel_floor_fraction", 0.1))

        control = cfg.get("control") or {}
        self._start_topic: str | None = control.get("start_topic")
        self._start_mode: str = control.get("start_mode", "maintained")
        self._pulse_s: float = float(control.get("pulse_s", 2.0))

        watch = cfg.get("sources") or {}
        self._t_run = watch.get("run_detect")
        self._t_power = watch.get("power")
        self._t_fuel = watch.get("fuel")
        self._t_grid = watch.get("grid_connected")     # the changeover / mains-present signal
        self._observed: dict[str, Any] = {}

        # Engine-safety constraints belong in the CONTRACT, not only in this class — publish
        # them so the dashboard and any controller obey the same limits without re-learning.
        self.constraints = {
            "genset.command": {
                "min_on_s": self.min_run_s,
                "min_off_s": self.cooldown_s,
                "max_cycles_per_hour": self.max_starts_per_hour,
                "switch_latency_s": self.crank_timeout_s,
            }
        }
        self.rated_power_w = self.rated_w
        self.failsafe = "off"          # a lost controller must not leave an engine running blind

        super().__init__(**kw)

        state_path = Path(state_dir or ".") / f"{self.site}.{self.device_id}.genset.json"
        self._state_file = state_path
        saved = self._load_state()
        # run_hours and starts are canonical COUNTERS — they must never go backwards, so they
        # survive a restart rather than resetting to zero and breaking every delta downstream.
        self._run_hours: float = float(saved.get("run_hours", 0.0))
        self._starts: int = int(saved.get("starts", 0))
        self._start_times: list[float] = list(saved.get("start_times", []))
        self._running_since: float | None = None
        self._stopped_at: float | None = saved.get("stopped_at")
        self._commanded: str = saved.get("commanded", "auto")
        self._last_tick = time.time()
        self._unsaved_s = 0.0

    # ---- persistence ----
    def _load_state(self) -> dict[str, Any]:
        try:
            return json.loads(self._state_file.read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_state(self) -> None:
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(json.dumps({
                "run_hours": round(self._run_hours, 6), "starts": self._starts,
                "start_times": self._start_times[-50:], "stopped_at": self._stopped_at,
                "commanded": self._commanded,
            }))
            self._unsaved_s = 0.0
        except OSError:
            pass                      # telemetry must not die because a disk is full

    # ---- observing the canonical topics this genset is assembled from ----
    def _on_connect(self, client, userdata, flags, rc):  # noqa: ANN001
        super()._on_connect(client, userdata, flags, rc)
        for topic in (self._t_run, self._t_power, self._t_fuel, self._t_grid):
            if topic:
                client.subscribe(topic, qos=1)

    def _on_message(self, client, userdata, msg):  # noqa: ANN001
        if msg.topic.endswith("/cmd"):
            super()._on_message(client, userdata, msg)
            return
        try:
            self._observed[msg.topic] = json.loads(msg.payload.decode())
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass

    def _value(self, topic: str | None) -> Any:
        env = self._observed.get(topic) if topic else None
        return env.get("v") if isinstance(env, dict) else env

    # ---- derived state ----
    @property
    def running(self) -> bool:
        """Prefer a real run-detect input; fall back to 'it is making power'. The fallback is
        weaker — an engine that is cranking or warming makes no power yet — which is exactly
        why crank_timeout_s exists rather than an instant verdict."""
        detected = self._value(self._t_run)
        if detected is not None:
            return detected in (True, "on", "running", 1)
        power = self._value(self._t_power)
        return bool(power is not None and float(power) > 0.02 * self.rated_w)

    @property
    def grid_connected(self) -> bool:
        return bool(self._value(self._t_grid))

    @property
    def fuel_fraction(self) -> float | None:
        fuel = self._value(self._t_fuel)
        return float(fuel) if fuel is not None else None

    def _starts_last_hour(self) -> int:
        cutoff = time.time() - 3600
        return sum(1 for t in self._start_times if t > cutoff)

    def read(self) -> dict[str, Any]:
        now = time.time()
        running = self.running

        if running and self._running_since is None:      # rising edge: a real start
            self._running_since = now
            self._starts += 1
            self._start_times.append(now)
            self._save_state()
        elif not running and self._running_since is not None:
            self._running_since = None
            self._stopped_at = now
            self._save_state()

        if running:
            elapsed = now - self._last_tick
            self._run_hours += elapsed / 3600
            # Persist by accumulated RUN time, not wall clock: a counter that only survives
            # a clean stop is a counter that resets on the crash you actually care about.
            self._unsaved_s += elapsed
            if self._unsaved_s >= self.save_every_s:
                self._save_state()
        self._last_tick = now

        power = self._value(self._t_power)
        readings: dict[str, Any] = {
            "genset.state": "running" if running else "off",
            "genset.command": self._commanded,
            "genset.mode": "auto" if self._commanded == "auto" else "manual",
            "genset.run_hours": round(self._run_hours, 4),
            "genset.starts": self._starts,
        }
        if power is not None and self.rated_w:
            readings["genset.load_fraction"] = round(
                min(max(float(power) / self.rated_w, 0.0), 1.0), 3)
        return readings

    # ---- the guarded command ----
    def on_command(self, metric: str, value: Any) -> None:
        if metric != "genset.command":
            raise CommandRefused("not_writable")
        if value == "start":
            self._guard_start()
            self._drive(True)
        elif value == "stop":
            self._guard_stop()
            self._drive(False)
        elif value != "auto":
            raise CommandRefused("out_of_range")
        self._commanded = value
        self._save_state()

    def _guard_start(self) -> None:
        if self.running:
            return                                   # idempotent: already what was asked for
        if self.grid_connected:
            # Cranking into a closed transfer switch is how a generator ends up paralleled
            # with the utility. The mechanical interlock is the real protection; this is the
            # software refusing to lean on it.
            raise CommandRefused("interlock")
        fuel = self.fuel_fraction
        if fuel is not None and fuel < self.fuel_floor:
            raise CommandRefused("no_fuel")
        if self._stopped_at is not None:
            elapsed = time.time() - self._stopped_at
            if elapsed < self.cooldown_s:
                raise CommandRefused("min_off_time",
                                     retry_after=int(self.cooldown_s - elapsed) + 1)
        if self._starts_last_hour() >= self.max_starts_per_hour:
            oldest = min(t for t in self._start_times if t > time.time() - 3600)
            raise CommandRefused("max_cycles",
                                 retry_after=int(oldest + 3600 - time.time()) + 1)

    def _guard_stop(self) -> None:
        if not self.running or self._running_since is None:
            return
        elapsed = time.time() - self._running_since
        if elapsed < self.min_run_s:
            # Short diesel runs wet-stack the engine. Refusing here means a controller that
            # changes its mind cannot quietly shorten the engine's life.
            raise CommandRefused("min_on_time", retry_after=int(self.min_run_s - elapsed) + 1)

    def _drive(self, closed: bool) -> None:
        """Close or open the remote-start loop through whatever relay owns it."""
        if not self._start_topic:
            raise CommandRefused("unreachable")
        self._publish(self._start_topic, json.dumps("on" if closed else "off"))
        if closed and self._start_mode == "pulse":
            time.sleep(self._pulse_s)
            self._publish(self._start_topic, json.dumps("off"))

    def on_command_state(self, metric: str, value: Any) -> Any:
        """Echo the COMMANDED mode. Whether the engine actually caught is a different
        question, and it is answered by genset.state from the run-detect input — an engine
        that fails to start must not be reported as running because it was asked to."""
        return value


def main() -> None:
    ap = argparse.ArgumentParser(description="Genset adapter (dry-contact retrofit)")
    ap.add_argument("--config", default="adapters/genset.yaml")
    ap.add_argument("--host", default=None, help="MQTT broker host (overrides the config)")
    ap.add_argument("--state-dir", default=".", help="where run-hour counters persist")
    args = ap.parse_args()

    cfg = yaml.safe_load(Path(args.config).read_text())
    broker = cfg.get("broker") or {}
    GensetAdapter(
        cfg,
        site=cfg["site"], device_id=cfg.get("device", "genset-01"),
        host=args.host or broker.get("host", "localhost"),
        port=int(broker.get("port", 1883)),
        state_dir=args.state_dir,
    ).run()


if __name__ == "__main__":
    main()
