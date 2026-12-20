"""
SchimaticBlue Energy — demonstration site simulator.

Emits canonical telemetry for a whole light-industrial facility with no hardware, over
the same adapter SDK, canonical schema and MQTT topics a real site uses. Nothing here is
demo-only plumbing: swap a simulator class for `adapters/orno_we516.py` against a real
Modbus meter and the dashboard, historian and carbon endpoint above it do not change.

    python -m demos.schimaticblue.simulator          # site "sbe-demo" on localhost:1883

Devices, matching the recommended demonstration scope in the feasibility response:

  main-meter            incoming 3-phase supply (Modbus)   src flips grid<->generator
  submeter-hvac         chillers + AHUs (Modbus)           electricity sub-metering
  submeter-production   production hall (Modbus)           electricity sub-metering
  relay-nonessential    sheddable load (Wi-Fi/MQTT)        the control path, writable
  genset-01             standby set + fuel burn            Scope 1 source data
  tank-01               diesel tank level                  fuel reconciliation
  env-office-01         temperature + humidity (Zigbee)    environmental, battery-powered
  env-plant-01          temperature + humidity (Zigbee)    environmental
  occ-office-01         occupancy count (Zigbee)           discrete/occupancy
  water-01              water flow + total (pulse)         the `medium` dimension
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from iotcore import Adapter, command, point  # noqa: E402

from outage import read_override  # noqa: E402
from site_state import (  # noqa: E402
    GENSET_RATED_W, TANK_CAPACITY_L, facility_at,
)

SITE = os.environ.get("SITE", "sbe-demo")
HOST = os.environ.get("MQTT_HOST", "localhost")
PORT = int(os.environ.get("MQTT_PORT", "1883"))
USERNAME = os.environ.get("MQTT_USERNAME")
PASSWORD = os.environ.get("MQTT_PASSWORD")
URL = os.environ.get("MQTT_URL")

# The one piece of state the dashboard can change. Read by every adapter that needs to
# know whether the sheddable load is drawing, so shedding it from the dashboard moves
# the main meter and the generator's fuel rate, not just a toggle graphic.
_shed_lock = threading.Lock()
_nonessential_on = True


def nonessential_on() -> bool:
    with _shed_lock:
        return _nonessential_on


def set_nonessential(on: bool) -> None:
    global _nonessential_on
    with _shed_lock:
        _nonessential_on = on


def facility():
    # read_override() is re-read every poll, so `outage.py on` takes effect at once
    return facility_at(time.time(), nonessential_on=nonessential_on(),
                       grid_override=read_override())


class SimulatedAdapter(Adapter):
    """Every reading this demo publishes is synthetic, and says so.

    The canonical schema already has the right word for it: `q: "simulated"` is defined as
    demo/synthetic data. Publishing a fabricated facility as `good` would put numbers that
    look like measurements in front of a client with nothing in the data distinguishing
    them from a real meter. The flag travels in the envelope, lands in the historian's
    `quality` column, and comes back through the read API, so anything built on this demo
    can tell at a glance that it is not instrumentation.
    """

    def publish(self, metric, value, *, channel="main", source=None, medium=None,
                quality="simulated", cid=None):
        super().publish(metric, value, channel=channel, source=source, medium=medium,
                        quality=quality, cid=cid)


class MainMeter(SimulatedAdapter):
    """Incoming supply meter. Publishes the src tag that drives the carbon split."""
    model = "orno.we-516"          # the real model this stands in for
    poll_interval = 1.0
    accuracy_class = "0.5"
    role = "meter"
    points = [
        point("electrical.voltage"),
        point("electrical.current"),
        point("electrical.active_power"),
        point("electrical.power_factor"),
        point("electrical.frequency"),
        point("electrical.energy"),
    ]

    def __init__(self, **kw):
        super().__init__(**kw)
        self._energy_wh = 482_500.0

    def read(self):
        f = facility()
        self.source = f.source                      # grid -> Scope 2, generator -> Scope 1
        power = f.total_w
        # Counter advances by exactly power x interval, so the carbon endpoint's
        # per-source estimate reconciles against this counter to the watt-hour.
        self._energy_wh += power * (self.poll_interval / 3600.0)
        voltage = (233.0 if f.grid_available else 228.0) + 2.5 * (f.total_w / 30_000.0)
        pf = 0.94 if f.grid_available else 0.91
        return {
            "electrical.voltage": round(voltage, 1),
            "electrical.current": round(power / (voltage * pf * 1.732), 2),
            "electrical.active_power": round(power, 0),
            "electrical.power_factor": round(pf, 3),
            "electrical.frequency": round(50.0 if f.grid_available else 49.7, 2),
            "electrical.energy": round(self._energy_wh, 1),
        }


class SubMeter(SimulatedAdapter):
    """A sub-metered circuit. Two instances prove sub-metering sums to the main meter."""
    model = "orno.we-516"
    poll_interval = 1.0
    accuracy_class = "1.0"
    role = "meter"
    fed_by = "main-meter"
    points = [point("electrical.active_power"), point("electrical.energy")]

    def __init__(self, *, circuit: str, start_wh: float, **kw):
        super().__init__(**kw)
        self._circuit = circuit
        self._energy_wh = start_wh

    def read(self):
        f = facility()
        self.source = f.source
        power = f.hvac_w if self._circuit == "hvac" else f.production_w
        self._energy_wh += power * (self.poll_interval / 3600.0)
        return {
            "electrical.active_power": round(power, 0),
            "electrical.energy": round(self._energy_wh, 1),
        }


class NonEssentialLoad(SimulatedAdapter):
    """The sheddable load. Writable relay: the command path, end to end."""
    model = "shelly.plus-1pm"
    poll_interval = 1.0
    role = "load"
    rated_power_w = 2_600.0
    priority = 10                  # shed first
    failsafe = "off"
    fed_by = "main-meter"
    points = [point("electrical.active_power"), point("device.relay")]
    commands = [command("device.relay")]

    def read(self):
        f = facility()
        self.source = f.source
        return {
            "electrical.active_power": round(f.nonessential_w, 0),
            "device.relay": "on" if nonessential_on() else "off",
        }

    def on_command(self, metric, value):
        if metric == "device.relay":
            on = value in ("on", 1, True, "1")
            set_nonessential(on)
            print(f"[relay-nonessential] {'ON' if on else 'SHED'} "
                  f"({'drawing' if on else 'dropped'} {self.rated_power_w:.0f} W)")

    def on_command_state(self, metric, value):
        return "on" if nonessential_on() else "off"


class Genset(SimulatedAdapter):
    """Standby set. fuel.consumed is the Scope 1 input the carbon endpoint reads."""
    model = "smartgen.hgm6120"
    poll_interval = 1.0
    source = "generator"
    role = "source"
    rated_power_w = GENSET_RATED_W
    points = [
        point("genset.state"),
        point("genset.load_fraction"),
        point("genset.run_hours"),
        point("fuel.consumed"),
    ]

    def __init__(self, **kw):
        super().__init__(**kw)
        self._run_hours = 1_284.6
        self._fuel_l = 9_417.2

    def read(self):
        f = facility()
        if f.genset_running:
            self._run_hours += self.poll_interval / 3600.0
            self._fuel_l += f.fuel_rate_l_per_h * (self.poll_interval / 3600.0)
        return {
            "genset.state": f.genset_state,
            "genset.load_fraction": round(f.genset_load_fraction, 3),
            "genset.run_hours": round(self._run_hours, 4),
            "fuel.consumed": round(self._fuel_l, 3),
        }


class DieselTank(SimulatedAdapter):
    """Ultrasonic tank level. Drains only while the set runs; refills on delivery."""
    model = "sim.ultrasonic-level"
    poll_interval = 2.0
    source = "generator"
    role = "meter"
    points = [point("fuel.level"), point("fuel.level_fraction")]

    def __init__(self, **kw):
        super().__init__(**kw)
        self._litres = 624.0

    def read(self):
        f = facility()
        self._litres -= f.fuel_rate_l_per_h * (self.poll_interval / 3600.0)
        if self._litres < 80.0:                 # a delivery arrives
            self._litres = 940.0
        return {
            "fuel.level": round(self._litres, 1),
            "fuel.level_fraction": round(self._litres / TANK_CAPACITY_L, 3),
        }


class EnvSensor(SimulatedAdapter):
    """Battery-powered Zigbee T/RH sensor, reached through a Zigbee2MQTT coordinator."""
    model = "aqara.wsdcgq11lm"
    poll_interval = 10.0
    points = [
        point("environment.temperature"),
        point("environment.humidity"),
        point("device.battery"),
    ]

    def __init__(self, *, zone: str, battery_pct: float, **kw):
        super().__init__(**kw)
        self._zone = zone
        self._battery = battery_pct

    def read(self):
        f = facility()
        temp = f.office_temp_c if self._zone == "office" else f.plant_temp_c
        rh = f.office_rh if self._zone == "office" else f.plant_rh
        self._battery = max(20.0, self._battery - 0.00002)
        return {
            "environment.temperature": round(temp, 1),
            "environment.humidity": round(rh, 1),
            "device.battery": round(self._battery, 1),
        }


class OccupancySensor(SimulatedAdapter):
    model = "aqara.rtcgq11lm"
    poll_interval = 10.0
    points = [point("environment.occupancy")]

    def read(self):
        return {"environment.occupancy": facility().occupancy}


class WaterMeter(SimulatedAdapter):
    """Pulse-output water meter. Carries `medium`, without which a flow reading cannot
    be attributed to a utility for cost or carbon."""
    model = "sim.pulse-flow"
    poll_interval = 5.0
    medium = "water"
    role = "meter"
    points = [
        point("flow.volumetric", medium="water"),
        point("flow.volume_total", medium="water"),
    ]

    def __init__(self, **kw):
        super().__init__(**kw)
        self._total_m3 = 18_402.6

    def read(self):
        f = facility()
        self._total_m3 += f.water_m3_per_h * (self.poll_interval / 3600.0)
        return {
            "flow.volumetric": round(f.water_m3_per_h, 3),
            "flow.volume_total": round(self._total_m3, 4),
        }


def main() -> None:
    kw = {"site": SITE, "host": HOST, "port": PORT, "broker_url": URL,
          "username": USERNAME, "password": PASSWORD}
    devices = [
        MainMeter(device_id="main-meter", **kw),
        SubMeter(device_id="submeter-hvac", circuit="hvac", start_wh=118_400.0, **kw),
        SubMeter(device_id="submeter-production", circuit="production",
                 start_wh=241_900.0, **kw),
        NonEssentialLoad(device_id="relay-nonessential", **kw),
        Genset(device_id="genset-01", **kw),
        DieselTank(device_id="tank-01", **kw),
        EnvSensor(device_id="env-office-01", zone="office", battery_pct=87.0, **kw),
        EnvSensor(device_id="env-plant-01", zone="plant", battery_pct=74.0, **kw),
        OccupancySensor(device_id="occ-office-01", **kw),
        WaterMeter(device_id="water-01", **kw),
    ]
    for d in devices:
        threading.Thread(target=d.run, daemon=True).start()
    print(f"SBE demo simulator running: site={SITE} broker={URL or f'{HOST}:{PORT}'}")
    print(f"  {len(devices)} devices: {', '.join(d.device_id for d in devices)}")
    from site_state import grid_available_at
    avail, _ = grid_available_at(time.time())
    print(f"  grid is currently {'UP' if avail else 'OUT'} on the facility schedule "
          f"(~19% of hours are outages)")
    print("  force a changeover on demand: python -m demos.schimaticblue.outage on")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nstopping")


if __name__ == "__main__":
    main()
