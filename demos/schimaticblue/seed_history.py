"""
Backfill 48 hours of history for the SchimaticBlue demonstration site.

Why this exists: charts and the carbon rollup are only convincing over a real span of
time, and nobody is going to leave a demo running for two days before a meeting. This
publishes canonical readings carrying PAST source timestamps, which the historian places
correctly on the timeline because `t` is assigned at the source and never at ingest.

That is not a shortcut around the architecture, it is the same mechanism an edge gateway
uses when it replays a buffered outage, so seeding the demo exercises the property rather
than bypassing it.

Counters are back-computed so they run continuously into the values the live simulator
starts from: no step change where the backfill ends and live data begins.

Publishing is paced and acknowledged in chunks. Without that, a burst overruns the
historian sink's insert rate, the broker's per-subscriber queue fills, and readings are
dropped with no error raised anywhere: the seed appears to succeed and the demo quietly
shows gaps. The row count is verified at the end rather than assumed.

    python -m demos.schimaticblue.seed_history            # 48 h at 15-minute resolution
    HOURS=72 STEP_S=300 python -m demos.schimaticblue.seed_history
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import paho.mqtt.client as mqtt

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "sdk"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from iotcore.broker import connect_kwargs, make_client  # noqa: E402
from site_state import facility_at  # noqa: E402

SITE = os.environ.get("SITE", "sbe-demo")
HOST = os.environ.get("MQTT_HOST", "localhost")
PORT = int(os.environ.get("MQTT_PORT", "1883"))
USERNAME = os.environ.get("MQTT_USERNAME")
PASSWORD = os.environ.get("MQTT_PASSWORD")      # EMQX edge JWT when seeding the cloud
# Same vocabulary as the adapters: wss://host/mqtt reaches a cloud broker through its TLS
# front door. Without this the seeder can only talk plaintext TCP to a local broker.
URL = os.environ.get("MQTT_URL")
HOURS = float(os.environ.get("HOURS", "48"))
STEP_S = float(os.environ.get("STEP_S", "900"))      # 15 minutes
CHUNK = int(os.environ.get("CHUNK", "250"))          # publishes per ack barrier

# Where the live simulator's counters begin. The backfill must arrive at these.
LIVE_START = {
    ("main-meter", "electrical.energy"): 482_500.0,
    ("submeter-hvac", "electrical.energy"): 118_400.0,
    ("submeter-production", "electrical.energy"): 241_900.0,
    ("genset-01", "fuel.consumed"): 9_417.2,
    ("water-01", "flow.volume_total"): 18_402.6,
}


def build_series(now: float):
    """Every reading to publish, as (topic_suffix, envelope-fields) keyed by timestamp."""
    steps = int(HOURS * 3600.0 / STEP_S)
    times = [now - (steps - i) * STEP_S for i in range(steps)]
    hours_per_step = STEP_S / 3600.0

    # First pass: instantaneous values, and the totals each counter must cover.
    gauges: list[dict] = []
    totals = {k: 0.0 for k in LIVE_START}
    for t in times:
        f = facility_at(t)
        gauges.append({"t": t, "f": f})
        totals[("main-meter", "electrical.energy")] += f.total_w * hours_per_step
        totals[("submeter-hvac", "electrical.energy")] += f.hvac_w * hours_per_step
        totals[("submeter-production", "electrical.energy")] += f.production_w * hours_per_step
        totals[("genset-01", "fuel.consumed")] += f.fuel_rate_l_per_h * hours_per_step
        totals[("water-01", "flow.volume_total")] += f.water_m3_per_h * hours_per_step

    # Counters start low enough that they land exactly on the live simulator's opening value.
    counters = {k: LIVE_START[k] - totals[k] for k in LIVE_START}

    out: list[tuple[str, dict]] = []
    seq = 0
    for row in gauges:
        t, f = row["t"], row["f"]
        ms = int(t * 1000)
        seq += 1

        def put(device: str, metric: str, value, **extra):
            # q:simulated — the same flag the live simulator sets, so backfilled and live
            # readings are equally and honestly labelled as synthetic.
            env = {"t": ms, "v": value, "seq": seq, "q": "simulated"}
            env.update(extra)
            out.append((f"{device}/main/{metric}", env))

        put("main-meter", "electrical.active_power", round(f.total_w, 0), src=f.source)
        put("main-meter", "electrical.voltage",
            round((233.0 if f.grid_available else 228.0), 1), src=f.source)
        put("submeter-hvac", "electrical.active_power", round(f.hvac_w, 0), src=f.source)
        put("submeter-production", "electrical.active_power",
            round(f.production_w, 0), src=f.source)
        put("env-office-01", "environment.temperature", round(f.office_temp_c, 1))
        put("env-office-01", "environment.humidity", round(f.office_rh, 1))
        put("env-plant-01", "environment.temperature", round(f.plant_temp_c, 1))
        put("occ-office-01", "environment.occupancy", f.occupancy)
        put("water-01", "flow.volumetric", round(f.water_m3_per_h, 3), medium="water")
        put("genset-01", "genset.load_fraction", round(f.genset_load_fraction, 3))

        counters[("main-meter", "electrical.energy")] += f.total_w * hours_per_step
        counters[("submeter-hvac", "electrical.energy")] += f.hvac_w * hours_per_step
        counters[("submeter-production", "electrical.energy")] += f.production_w * hours_per_step
        counters[("genset-01", "fuel.consumed")] += f.fuel_rate_l_per_h * hours_per_step
        counters[("water-01", "flow.volume_total")] += f.water_m3_per_h * hours_per_step

        put("main-meter", "electrical.energy",
            round(counters[("main-meter", "electrical.energy")], 1), src=f.source)
        put("submeter-hvac", "electrical.energy",
            round(counters[("submeter-hvac", "electrical.energy")], 1), src=f.source)
        put("submeter-production", "electrical.energy",
            round(counters[("submeter-production", "electrical.energy")], 1), src=f.source)
        put("genset-01", "fuel.consumed",
            round(counters[("genset-01", "fuel.consumed")], 3))
        put("water-01", "flow.volume_total",
            round(counters[("water-01", "flow.volume_total")], 4), medium="water")
    return out


def main() -> None:
    now = time.time()
    series = build_series(now)
    broker = connect_kwargs(URL, HOST, PORT)
    client = make_client(f"{SITE}.seed", broker, username=USERNAME, password=PASSWORD)
    client.max_inflight_messages_set(CHUNK)
    client.connect(broker.host, broker.port, keepalive=30)
    client.loop_start()
    print(f"seeding {HOURS:.0f} h at {STEP_S:.0f} s resolution: "
          f"{len(series)} readings -> {URL or f'{HOST}:{PORT}'}")

    pending = []
    for i, (suffix, env) in enumerate(series, start=1):
        # retain=False: this is history, not current state. The live simulator owns the
        # retained last-known value, so a dashboard connecting later shows now, not then.
        pending.append(client.publish(f"ms/{SITE}/{suffix}", json.dumps(env),
                                      qos=1, retain=False))
        if len(pending) >= CHUNK:
            for mi in pending:
                mi.wait_for_publish(timeout=10)
            pending.clear()
            time.sleep(0.35)           # let the sink's inserts drain behind the acks
            print(f"  {i}/{len(series)}")
    for mi in pending:
        mi.wait_for_publish(timeout=10)
    time.sleep(3.0)
    client.loop_stop()
    client.disconnect()

    expected_per_metric = int(HOURS * 3600.0 / STEP_S)
    print(f"published {len(series)} readings covering the last {HOURS:.0f} h "
          f"({expected_per_metric} per metric)")
    verify(expected_per_metric)


def verify(expected: int) -> None:
    """Count what actually landed. A seed that silently half-arrived is worse than one
    that fails loudly, because the demo still starts and the charts still draw."""
    api = os.environ.get("API", "http://localhost:8090")
    # The hosted API requires a bearer token; the dev one does not. Without this the
    # verification step reports a 401 and tells you nothing about whether data landed.
    api_token = os.environ.get("API_TOKEN") or os.environ.get("MQTT_PASSWORD")
    try:
        import urllib.request
        req_headers = {"Authorization": f"Bearer {api_token}"} if api_token else {}
        url = (f"{api}/{SITE}/readings?metric=electrical.active_power"
               f"&device=main-meter&start="
               f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(time.time() - HOURS * 3600))}"
               "&limit=50000")
        with urllib.request.urlopen(
                urllib.request.Request(url, headers=req_headers), timeout=20) as r:
            rows = json.loads(r.read())["rows"]
    except Exception as e:                                    # noqa: BLE001
        print(f"could not verify against {api}: {e}")
        return
    got = len(rows)
    # Live simulator rows land in the same window, so the count is a floor, not equality.
    if got < expected * 0.98:
        print(f"WARNING: main-meter active_power has {got} rows, expected at least "
              f"{expected}. Readings were dropped; re-run with a larger CHUNK pause.")
    else:
        print(f"verified: main-meter active_power has {got} rows "
              f"(>= {expected} seeded, plus live)")


if __name__ == "__main__":
    main()
