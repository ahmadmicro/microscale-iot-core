"""Schedules on the hub (docs/hub.md): switch a point at set times, with or without the internet.

Schedules sit in the hub's config, so a partner sets them when installing the site:

    schedules:
      - name: Security lights on
        at: "18:30"
        days: [mon, tue, wed, thu, fri, sat, sun]    # default: every day
        device: zb-a1b2c3
        channel: main                               # default: main
        metric: device.relay                        # default: device.relay
        value: "on"                                 # device.relay takes on / off
        priority: 40                                # optional, 0-100 (a hold's priority)

Each one is a command on the hub's own broker, as the dashboard would send it, marked
`by: schedule` and with an id made from the schedule and the minute (the same id if a restart
right after the time sends it again; a switch told the state it is in does nothing). A time
missed while the hub was off is not made up later: a light that should have come on at 18:30
is not switched at 02:00 because the hub came back then.

    python -m hub.scheduler /config/hub.yaml
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk"))

import yaml  # noqa: E402

from iotcore import schema  # noqa: E402
from iotcore.broker import connect_kwargs, make_client  # noqa: E402

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
GRACE_S = 90            # a time is still "now" this long after it passes (a slow start, a reconnect)


@dataclass(frozen=True)
class Schedule:
    name: str
    hour: int
    minute: int
    days: frozenset[int]
    device: str
    channel: str
    metric: str
    value: Any
    priority: int | None

    @property
    def slug(self) -> str:
        return re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-")[:40] or "schedule"


def parse(entries: list[dict] | None) -> list[Schedule]:
    """Check every schedule before any runs: a typo is an error at start, not a dark yard."""
    out: list[Schedule] = []
    for i, e in enumerate(entries or []):
        where = f"schedules[{i}] ({e.get('name') or 'no name'})"
        m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(e.get("at", "")))
        if not m:
            raise ValueError(f"{where}: at must be HH:MM, got {e.get('at')!r}")
        days = e.get("days") or DAYS
        bad = [d for d in days if str(d).lower()[:3] not in DAYS]
        if bad:
            raise ValueError(f"{where}: unknown days {bad}")
        if not e.get("device"):
            raise ValueError(f"{where}: no device")
        metric = e.get("metric", "device.relay")
        if "value" not in e:
            raise ValueError(f"{where}: no value")
        prio = e.get("priority")
        try:
            schema.build_command(metric, e["value"], priority=prio)
        except schema.SchemaError as err:
            raise ValueError(f"{where}: {err}") from None
        out.append(Schedule(name=str(e.get("name") or f"schedule {i + 1}"), hour=int(m[1]), minute=int(m[2]),
                            days=frozenset(DAYS.index(str(d).lower()[:3]) for d in days),
                            device=str(e["device"]), channel=str(e.get("channel", "main")),
                            metric=metric, value=e["value"], priority=prio))
    return out


def due(schedules: list[Schedule], now: datetime, last: datetime | None) -> list[tuple[Schedule, datetime]]:
    """Schedules whose time fell in (last, now], and no more than GRACE_S ago."""
    start = max(last or now - timedelta(seconds=GRACE_S), now - timedelta(seconds=GRACE_S))
    hits = []
    for s in schedules:
        for day in (now.date() - timedelta(days=1), now.date()):
            at = datetime(day.year, day.month, day.day, s.hour, s.minute, tzinfo=now.tzinfo)
            if at.weekday() in s.days and start < at <= now:
                hits.append((s, at))
    return hits


class Scheduler:
    def __init__(self, cfg: dict, *, clock: Callable[[], datetime] | None = None, client=None):  # noqa: ANN001
        self.schedules = parse(cfg.get("schedules"))
        self._clock = clock or (lambda: datetime.now().astimezone())
        self.site = cfg.get("site") or ""
        self._last: datetime | None = None
        self._client = client
        self._cfg = cfg

    def commands(self, now: datetime) -> list[tuple[str, dict]]:
        out = []
        for s, at in due(self.schedules, now, self._last):
            cmd = schema.build_command(s.metric, s.value, cmd_id=f"sched-{s.slug}-{at:%Y%m%dT%H%M}",
                                       by="schedule", priority=s.priority, reason=s.name)
            out.append((f"ms/{self.site}/{s.device}/{s.channel}/{s.metric}/cmd", cmd))
        self._last = now
        return out

    def tick(self) -> list[tuple[str, dict]]:
        sent = self.commands(self._clock())
        for topic, cmd in sent:
            self._client.publish(topic, json.dumps(cmd), qos=1, retain=False)
            print(f"scheduler: {cmd['reason']}: {topic} = {cmd['v']!r}")
        return sent


def _site_from_link(cfg: dict) -> str:
    """The hub learns its site from its key; the cloud link writes it down."""
    ident = Path(cfg.get("state_dir", "/data")) / "identity.json"
    for _ in range(600):
        try:
            return json.loads(ident.read_text())["site"]
        except (OSError, ValueError, KeyError):
            time.sleep(5)
    raise SystemExit("the hub does not know its site yet (the cloud link writes it on first contact)")


def main() -> None:
    ap = argparse.ArgumentParser(description="Microscale hub scheduler")
    ap.add_argument("config", type=Path)
    args = ap.parse_args()
    cfg = yaml.safe_load(args.config.read_text()) or {}
    sched = Scheduler(cfg)
    if not sched.schedules:
        print("scheduler: no schedules in the config; idle")
        while True:
            time.sleep(3600)
    sched.site = cfg.get("site") or _site_from_link(cfg)
    lb = cfg.get("local_broker") or {}
    broker = connect_kwargs(lb.get("url"), lb.get("host", "127.0.0.1"), int(lb.get("port", 1883)))
    pw = lb.get("password") or Path(lb["password_file"]).read_text().strip()
    client = make_client(f"{sched.site}.scheduler", broker, username=lb.get("username", "hub"), password=pw)
    client.connect_async(broker.host, broker.port, keepalive=30)
    client.loop_start()
    sched._client = client
    print(f"scheduler: {len(sched.schedules)} schedules for {sched.site}")
    while True:
        sched.tick()
        time.sleep(15)


if __name__ == "__main__":
    main()
