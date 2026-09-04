"""Genset adapter: canonical telemetry from a retrofitted generator, and a start command
that refuses when starting would damage the engine or the installation.

The guard tests are the point of this file. `genset.command` cranks a real engine, so every
refusal path here is a thing that must not be possible to do by accident from a dashboard, a
script, or a controller with a bug.
"""
import json
import threading
import time

import pytest

from conftest import wait_for
from iotcore import CommandRefused, schema

from adapters.genset import GensetAdapter

SITE = "t-gen"
BASE = f"ms/{SITE}/genset-t1"

CFG = {
    "site": SITE,
    "engine": {
        "rated_w": 5000, "min_run_min": 45, "cooldown_min": 5,
        "max_starts_per_hour": 4, "fuel_floor_fraction": 0.10,
    },
    "control": {"start_topic": f"ms/{SITE}/relay-gen/main/device.relay/cmd"},
    "sources": {
        "run_detect": f"ms/{SITE}/gen-contact/main/environment.contact",
        "power": f"ms/{SITE}/gen-meter/main/electrical.active_power",
        "fuel": f"ms/{SITE}/tank-01/main/fuel.level_fraction",
        "grid_connected": f"ms/{SITE}/changeover-01/main/grid.available",
    },
}


def make(tmp_path, device="genset-t1", **overrides):
    cfg = json.loads(json.dumps(CFG))
    cfg.update(overrides)
    GensetAdapter.poll_interval = 0.5
    return GensetAdapter(cfg, site=SITE, device_id=device, state_dir=str(tmp_path))


@pytest.fixture
def running():
    """Start adapters and STOP them at teardown. A daemon thread left polling forever adds
    broker traffic to every later test in the session — which is how an unrelated suite
    starts failing for no visible reason."""
    started = []

    def start(adapter):
        threading.Thread(target=adapter.run, daemon=True).start()
        started.append(adapter)
        return adapter

    yield start
    for adapter in started:
        adapter.stop()


def observe(adapter, topic_key, value):
    """Simulate an observed canonical reading arriving on one of the adapter's sources."""
    adapter._observed[CFG["sources"][topic_key]] = {"v": value}


# ---- engine-safety guards (no broker needed) ----

def test_start_refuses_while_the_transfer_switch_says_mains_is_connected(tmp_path):
    """Cranking into a closed changeover is how a generator ends up paralleled with the
    utility. The mechanical interlock is the real protection; the software must not lean on it."""
    gen = make(tmp_path)
    observe(gen, "grid_connected", True)

    with pytest.raises(CommandRefused) as exc:
        gen.on_command("genset.command", "start")
    assert exc.value.err == "interlock"


def test_start_refuses_below_the_fuel_floor(tmp_path):
    """A start that cannot complete is worse than no start — it burns the last of the fuel
    and the starter battery, and leaves the plan believing a generator is available."""
    gen = make(tmp_path)
    observe(gen, "fuel", 0.04)

    with pytest.raises(CommandRefused) as exc:
        gen.on_command("genset.command", "start")
    assert exc.value.err == "no_fuel"


def test_start_refuses_inside_the_cooldown_and_says_when_to_retry(tmp_path):
    gen = make(tmp_path)
    gen._stopped_at = time.time() - 60          # stopped a minute ago, cooldown is five

    with pytest.raises(CommandRefused) as exc:
        gen.on_command("genset.command", "start")
    assert exc.value.err == "min_off_time"
    assert 200 < exc.value.retry_after <= 241   # a controller can schedule instead of polling


def test_start_refuses_after_too_many_starts_in_an_hour(tmp_path):
    """A controller stuck in a loop must not be able to crank an engine to death."""
    gen = make(tmp_path)
    gen._start_times = [time.time() - 600] * 4  # four starts already, limit is four

    with pytest.raises(CommandRefused) as exc:
        gen.on_command("genset.command", "start")
    assert exc.value.err == "max_cycles"
    assert exc.value.retry_after > 0


def test_stop_refuses_before_the_minimum_run_time(tmp_path):
    """Short diesel runs wet-stack the engine. A controller that changes its mind must not be
    able to quietly shorten the machine's life."""
    gen = make(tmp_path)
    gen._running_since = time.time() - 120      # running two minutes, minimum is forty-five
    observe(gen, "run_detect", True)

    with pytest.raises(CommandRefused) as exc:
        gen.on_command("genset.command", "stop")
    assert exc.value.err == "min_on_time"
    assert exc.value.retry_after > 2500


def test_stop_is_allowed_once_the_minimum_run_time_has_passed(tmp_path):
    gen = make(tmp_path)
    gen._running_since = time.time() - 3600
    observe(gen, "run_detect", True)
    gen._drive = lambda closed: None

    gen.on_command("genset.command", "stop")    # no refusal
    assert gen._commanded == "stop"


def test_starting_an_already_running_engine_is_idempotent(tmp_path):
    gen = make(tmp_path)
    observe(gen, "run_detect", True)
    gen._drive = lambda closed: None

    gen.on_command("genset.command", "start")   # must not refuse, must not double-crank
    assert gen._commanded == "start"


def test_a_clean_start_passes_every_guard(tmp_path):
    gen = make(tmp_path)
    observe(gen, "grid_connected", False)
    observe(gen, "fuel", 0.8)
    driven = []
    gen._drive = lambda closed: driven.append(closed)

    gen.on_command("genset.command", "start")
    assert driven == [True]


def test_an_unwritable_metric_is_refused(tmp_path):
    gen = make(tmp_path)
    with pytest.raises(CommandRefused) as exc:
        gen.on_command("genset.run_hours", 5)
    assert exc.value.err == "not_writable"


def test_every_refusal_uses_a_code_the_ack_schema_accepts(tmp_path):
    """A refusal a consumer cannot parse is not much better than silence."""
    gen = make(tmp_path)
    for setup, expected in (
        (lambda: observe(gen, "grid_connected", True), "interlock"),
        (lambda: observe(gen, "fuel", 0.01), "no_fuel"),
    ):
        gen._observed.clear()
        setup()
        with pytest.raises(CommandRefused) as exc:
            gen.on_command("genset.command", "start")
        assert exc.value.err == expected
        schema.build_ack("c-1", False, err=exc.value.err)   # raises if the code is unknown


# ---- derived telemetry ----

def test_run_hours_and_starts_accumulate_across_a_restart(tmp_path):
    """Both are canonical COUNTERS. Resetting them on restart would break every delta a
    consumer computes — including the historian's energy and runtime rollups."""
    gen = make(tmp_path)
    observe(gen, "run_detect", True)
    gen.read()                                   # rising edge -> one start
    gen._last_tick -= 1800                       # pretend half an hour of running
    gen.read()
    assert gen._starts == 1
    assert gen._run_hours == pytest.approx(0.5, abs=0.01)

    revived = make(tmp_path)                     # same state dir = same generator
    assert revived._starts == 1
    assert revived._run_hours == pytest.approx(0.5, abs=0.01)


def test_load_fraction_is_measured_against_the_nameplate(tmp_path):
    gen = make(tmp_path)
    observe(gen, "power", 1750)
    assert gen.read()["genset.load_fraction"] == pytest.approx(0.35, abs=0.001)


def test_running_falls_back_to_output_power_without_a_run_detect_input(tmp_path):
    """A retrofit may have no run-detect contact. Making power is weaker evidence — a
    cranking engine makes none — but it is better than nothing, and it is why the crank
    timeout exists rather than an instant verdict."""
    cfg = json.loads(json.dumps(CFG))
    cfg["sources"].pop("run_detect")
    GensetAdapter.poll_interval = 0.5
    gen = GensetAdapter(cfg, site=SITE, device_id="genset-t9", state_dir=str(tmp_path))

    assert not gen.running
    gen._observed[cfg["sources"]["power"]] = {"v": 2200}
    assert gen.running


def test_state_reports_the_engine_not_the_instruction(tmp_path):
    """An engine that fails to start must never be reported as running because it was asked
    to. genset.command is what was asked; genset.state is what the machine is doing."""
    gen = make(tmp_path)
    observe(gen, "grid_connected", False)
    observe(gen, "fuel", 0.8)
    gen._drive = lambda closed: None

    gen.on_command("genset.command", "start")
    readings = gen.read()
    assert readings["genset.command"] == "start"
    assert readings["genset.state"] == "off"     # nothing has confirmed it caught

    observe(gen, "run_detect", True)
    assert gen.read()["genset.state"] == "running"


# ---- end to end over a real broker ----

def test_publishes_canonical_genset_topics(broker, observer, running, tmp_path):
    obs = observer(f"ms/{SITE}/#")
    gen = running(make(tmp_path, device="genset-t2"))

    assert wait_for(lambda: obs.env(f"ms/{SITE}/genset-t2/main/genset.state"), timeout=10)
    assert obs.env(f"ms/{SITE}/genset-t2/main/genset.state")["v"] == "off"
    assert obs.env(f"ms/{SITE}/genset-t2/main/genset.state")["src"] == "generator"
    assert obs.env(f"ms/{SITE}/genset-t2/main/genset.run_hours")["v"] == 0


def test_descriptor_publishes_the_engine_safety_constraints(broker, observer, running, tmp_path):
    """These belong in the CONTRACT so the dashboard and any controller obey the same limits
    without each re-learning that a starter motor is not a relay."""
    obs = observer(f"ms/{SITE}/#")
    gen = running(make(tmp_path, device="genset-t3"))

    assert wait_for(lambda: obs.seen.get(f"ms/{SITE}/genset-t3/$meta"), timeout=10)
    desc = json.loads(obs.seen[f"ms/{SITE}/genset-t3/$meta"])
    limits = desc["channels"][0]["constraints"]["genset.command"]
    assert limits["min_on_s"] == 2700            # 45 minutes
    assert limits["min_off_s"] == 300
    assert limits["max_cycles_per_hour"] == 4
    assert desc["failsafe"] == "off"


def test_a_refused_start_acks_with_the_reason(broker, observer, running, tmp_path):
    """The whole reason the command plane carries acks: a controller must learn that its
    instruction did NOT land, and why, rather than inferring success from silence."""
    obs = observer(f"ms/{SITE}/#")
    gen = running(make(tmp_path, device="genset-t4"))
    assert wait_for(lambda: obs.env(f"ms/{SITE}/genset-t4/main/genset.state"), timeout=10)

    obs.publish(f"ms/{SITE}/changeover-01/main/grid.available",
                json.dumps({"t": 0, "v": True}), qos=1, retain=True)
    time.sleep(0.5)
    obs.publish(f"ms/{SITE}/genset-t4/main/genset.command/cmd",
                json.dumps(schema.build_command("genset.command", "start", cmd_id="g-1",
                                                by="hems-agent", ttl=60)), qos=1)

    assert wait_for(lambda: obs.env(f"ms/{SITE}/genset-t4/main/genset.command/ack"), timeout=10)
    ack = obs.env(f"ms/{SITE}/genset-t4/main/genset.command/ack")
    assert ack["ok"] is False and ack["err"] == "interlock" and ack["id"] == "g-1"


def test_an_accepted_start_closes_the_remote_start_relay(broker, observer, running, tmp_path):
    obs = observer(f"ms/{SITE}/#")
    gen = running(make(tmp_path, device="genset-t5"))
    assert wait_for(lambda: obs.env(f"ms/{SITE}/genset-t5/main/genset.state"), timeout=10)

    obs.publish(f"ms/{SITE}/tank-01/main/fuel.level_fraction",
                json.dumps({"t": 0, "v": 0.75}), qos=1, retain=True)
    time.sleep(0.5)
    obs.publish(f"ms/{SITE}/genset-t5/main/genset.command/cmd",
                json.dumps(schema.build_command("genset.command", "start", cmd_id="g-2")), qos=1)

    assert wait_for(lambda: obs.seen.get(CFG["control"]["start_topic"]), timeout=10)
    assert json.loads(obs.seen[CFG["control"]["start_topic"]]) == "on"
    assert obs.env(f"ms/{SITE}/genset-t5/main/genset.command/ack")["ok"] is True
