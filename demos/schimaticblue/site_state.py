"""
Shared physical state for the SchimaticBlue demonstration site.

The point of this module: the devices in the demo are not independent random-number
generators. One facility model drives all of them, so what the dashboard shows is
physically coherent and survives an energy consultant reading it closely:

  - sub-meter loads sum to the main meter (plus a base load), within metering noise;
  - the generator runs only while the grid is out, and the changeover is visible;
  - diesel is consumed only while the generator runs, at a rate that tracks load;
  - the main meter's `src` tag flips grid⇄generator with the changeover, which is what
    makes the Scope 1 / Scope 2 split in /{site}/energy real rather than decorative;
  - the cumulative energy counter advances by exactly power x interval, so the carbon
    endpoint's per-source estimate reconciles against the counter.

`facility_at(t)` is a pure function of wall-clock time, so the live simulator and the
history backfill produce the same facility. Backfilled history therefore agrees with
whatever the dashboard is showing live.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

# ── Facility model ────────────────────────────────────────────────────────────
# A light industrial site: offices plus a production hall, grid supply with a diesel
# standby set. Numbers chosen to be plausible for a Nigerian facility of this size.

BASE_LOAD_W = 4_200.0          # lighting, small power, IT, always on
HVAC_RATED_W = 11_000.0        # chillers + AHUs, modulates with office temperature
PRODUCTION_RATED_W = 18_500.0  # production hall, follows the shift pattern
NONESSENTIAL_W = 2_600.0       # the load the demo sheds from the dashboard

GENSET_RATED_W = 45_000.0
GENSET_NO_LOAD_L_PER_H = 1.9   # diesel burned at idle
GENSET_FULL_LOAD_L_PER_H = 12.4
GENSET_START_DELAY_S = 8.0     # changeover dead time, visible on the dashboard

TANK_CAPACITY_L = 1_000.0

# ── Grid availability ─────────────────────────────────────────────────────────
# Outages are modelled on the real thing: a handful of irregular blocks per day,
# hour-scale rather than minute-scale, averaging roughly six hours off.
#
# Deliberately NOT a short repeating cycle. A cycle measured in seconds aliases against
# any history sampling interval that happens to be a multiple of it, which silently puts
# every backfilled reading at the same point in the cycle. The schedule below is keyed to
# the half-hour slot of the day, so it has hour-scale features and cannot alias.
#
# For a live changeover on demand during a meeting, the presenter overrides this with
# `python -m demos.schimaticblue.outage on` rather than waiting for the schedule.
OUTAGE_SLOT_MINUTES = 30
OUTAGE_PROBABILITY = 0.26      # ~6.2 h/day once adjacent slots merge


def _slot_is_outage(day: int, slot: int) -> bool:
    """Deterministic, irregular, and stable for a given day: the same 48 h window looks
    the same every time it is queried, so history and live data agree."""
    h = (day * 2_654_435_761 + slot * 40_503) & 0xFFFFFFFF
    h ^= h >> 13
    h = (h * 1_274_126_177) & 0xFFFFFFFF
    h ^= h >> 16
    return (h % 1000) < int(OUTAGE_PROBABILITY * 1000)


def grid_available_at(t: float) -> tuple[bool, float]:
    """(grid_available, seconds_since_this_outage_began). The second value drives the
    changeover dead time, so the generator start delay is correct even for history."""
    slot_s = OUTAGE_SLOT_MINUTES * 60.0
    day = int(t // 86400)
    slot = int((t % 86400) // slot_s)
    if not _slot_is_outage(day, slot):
        return True, 0.0
    # Walk back over merged slots to find when this outage actually started.
    elapsed = (t % 86400) % slot_s
    s, d = slot, day
    while True:
        s -= 1
        if s < 0:
            s, d = int(86400 // slot_s) - 1, d - 1
        if not _slot_is_outage(d, s):
            break
        elapsed += slot_s
    return False, elapsed


@dataclass
class Facility:
    grid_available: bool
    genset_running: bool
    genset_state: str            # off | running | fault
    source: str                  # grid | generator
    hvac_w: float
    production_w: float
    nonessential_w: float
    base_w: float
    total_w: float
    genset_load_fraction: float
    fuel_rate_l_per_h: float
    office_temp_c: float
    office_rh: float
    plant_temp_c: float
    plant_rh: float
    occupancy: int
    water_m3_per_h: float


def _shift_factor(t: float) -> float:
    """Production output over a working day. Two shifts with a lull between them."""
    hour = (t / 3600.0) % 24.0
    if 7.0 <= hour < 12.0:
        return 0.72 + 0.18 * math.sin((hour - 7.0) / 5.0 * math.pi)
    if 12.0 <= hour < 13.5:
        return 0.22
    if 13.5 <= hour < 18.0:
        return 0.68 + 0.20 * math.sin((hour - 13.5) / 4.5 * math.pi)
    return 0.06


def _office_temp(t: float) -> float:
    """Ambient swing; the HVAC load follows it."""
    hour = (t / 3600.0) % 24.0
    return 24.5 + 3.2 * math.sin((hour - 9.0) / 24.0 * 2 * math.pi)


def _occupancy(t: float) -> int:
    hour = (t / 3600.0) % 24.0
    if 8.0 <= hour < 17.0:
        return int(18 + 9 * math.sin((hour - 8.0) / 9.0 * math.pi))
    return 1 if 6.0 <= hour < 20.0 else 0


def facility_at(t: float, *, nonessential_on: bool = True,
                grid_override: bool | None = None) -> Facility:
    """The whole site at wall-clock time `t`. Pure: same t gives the same facility.

    `grid_override` forces the grid on (True) or off (False) for the presenter-driven
    changeover; None follows the schedule.
    """
    if grid_override is None:
        grid_available, outage_elapsed = grid_available_at(t)
    else:
        grid_available, outage_elapsed = grid_override, 1e6
    # The set needs a few seconds to accept load after the grid drops.
    genset_running = (not grid_available) and outage_elapsed >= GENSET_START_DELAY_S

    office_temp = _office_temp(t)
    # HVAC modulates on cooling demand above a 22 C setpoint, floored at a trim load.
    cooling_demand = max(0.0, (office_temp - 22.0) / 6.0)
    hvac = HVAC_RATED_W * min(1.0, 0.22 + 0.78 * cooling_demand)

    production = PRODUCTION_RATED_W * _shift_factor(t)
    # Production trips out during the changeover dead time; the base load rides through
    # on the UPS, which is why the main meter never reads zero.
    if not grid_available and not genset_running:
        production = 0.0
        hvac = 0.0

    nonessential = NONESSENTIAL_W if nonessential_on else 0.0
    base = BASE_LOAD_W + 260.0 * math.sin(t / 37.0)
    total = base + hvac + production + nonessential

    load_fraction = min(1.0, total / GENSET_RATED_W) if genset_running else 0.0
    fuel_rate = (GENSET_NO_LOAD_L_PER_H
                 + (GENSET_FULL_LOAD_L_PER_H - GENSET_NO_LOAD_L_PER_H) * load_fraction
                 ) if genset_running else 0.0

    return Facility(
        grid_available=grid_available,
        genset_running=genset_running,
        genset_state="running" if genset_running else "off",
        source="generator" if genset_running else "grid",
        hvac_w=hvac,
        production_w=production,
        nonessential_w=nonessential,
        base_w=base,
        total_w=total,
        genset_load_fraction=load_fraction,
        fuel_rate_l_per_h=fuel_rate,
        office_temp_c=office_temp,
        office_rh=58.0 + 9.0 * math.sin(t / 900.0),
        plant_temp_c=office_temp + 4.8 + 1.1 * math.sin(t / 420.0),
        plant_rh=47.0 + 7.0 * math.sin(t / 1100.0),
        occupancy=_occupancy(t),
        water_m3_per_h=(1.4 + 0.9 * _shift_factor(t)) if _shift_factor(t) > 0.1 else 0.15,
    )
