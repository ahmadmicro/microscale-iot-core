# Device profiles

One file per device family — inverters, charge controllers and battery BMSes.
**Adding a device is a file, not a module** — the facade (`sdk/iotcore/profile.py`) and the
bridge (`adapters/profile_bridge.py`) are already written.

A hybrid inverter is the most valuable device on an energy site: it reports PV, battery, grid
and load in one place, and it holds the setpoints (grid-charge, charge current, output priority)
that are the highest-leverage actuators in a building. It is also the least standardised device
in the catalog — every vendor has its own register map, and several sell the same OEM platform
under different names. So this follows the repo's path-B pattern (see
[`docs/device-integration.md`](../../docs/device-integration.md)): one bridge, config per model.

## Transports

| `transport` | Covers | Addressing |
|---|---|---|
| `modbus-rtu` / `modbus-tcp` | Deye, Sunsynk, SRNE, Growatt, most Chinese hybrids | `register`, `type`, `scale` |
| `voltronic-pip` | the Axpert/PIP text protocol and everything rebadged from it | `command`, `index` |
| `pylontech-console` | Pylontech, Dyness and compatible clones (read-only) | `index`, `pack` |

`modbus-tcp` is the same map through an RS-485-to-Ethernet gateway — useful when the inverter
is in a cabinet away from the gateway.

## What a profile must do

Whatever the transport, a profile **must produce the same canonical metrics**, so nothing
downstream learns which inverter is installed. That obligation is enforced when the profile
loads, not at runtime:

- every `metric` exists in the canonical registry;
- every `write` target is `writable: true` in the registry;
- every value in an enum `map` is one the registry's enum actually permits;
- no duplicate `(metric, channel)`;
- `source` tags are valid (`grid` / `solar` / `battery` / `generator`);
- the transport's required addressing fields are present.

A profile that would publish something the contract cannot carry fails at load, rather than three
hours into a night plan. `tests/test_profiles.py` runs this for every shipped profile
with no hardware and no broker.

## Conventions

- **Per-string PV rides channels**, not per-string metrics: `channel: mppt-1`, `mppt-2`. Same
  mechanism the 3-phase meter uses for `L1`/`L2`/`L3`. Grid and load readings likewise go on
  `grid` and `load` channels, totals on `main`.
- **Signed means signed.** `battery.power` and `battery.current` are positive when charging.
  Families that report charge and discharge as two positive fields use `minus_index` to produce
  one signed number.
- **Enum maps are declared once** under `maps:` as canonical → raw, and referenced by both
  `read` and `write`. A read inverts it automatically, so a read-back can never disagree with
  what a write meant.
- **`status:` is a promise about data quality.** `verified` means it has been read against the
  inverter's own display on real hardware. `unverified` is a hypothesis. `reference` is a
  fixture. The bridge prints a warning for anything but `verified`, and
  `--check` says so too.

## Adding a real vendor profile

```bash
# identify an unknown inverter (read-only; nothing here changes a setting)
python -m adapters.profile_bridge --probe --serial /dev/ttyUSB0

# validate a profile you have written — no hardware, no broker
python -m adapters.profile_bridge --profile my-inverter --check

# run it
python -m adapters.profile_bridge --profile my-inverter --serial /dev/ttyUSB0 \
    --site habeeb-lagos --device inverter-01
```

1. Get the register map — manufacturer document first, community map second. Mark the profile
   `status: unverified` until it has met its hardware.
2. Map only what you can confirm. A missing point is a gap; a wrong scale is a lie that
   propagates into the historian and every plan built on it.
3. Confirm scaling against the LCD at **two** operating points — a factor-of-10 error hides at
   zero.
4. Enable `write:` last, one reversible setpoint at a time. Never bulk-write a map you
   discovered by probing.
5. Deposit `catalog/<model>.yaml` with the gate result, bench measurements and sourcing. Every
   engagement owes the catalog at least one entry.

## Shipped

Aimed at the brands that actually sell in this market. **Nothing here is `verified` yet** —
none has met its hardware, and that word is reserved for when one has.

| Profile | Covers | Status |
|---|---|---|
| `deye-sg04lp1` | Deye SUN-*K-SG04LP1 / SG01LP1, and Sunsynk (same hardware) — the most widely installed hybrid in Nigeria | **unverified**, community map, writes disabled ([catalog](../../catalog/deye-sun-sg04lp1.yaml)) |
| `voltronic-axpert` | The Axpert/PIP rebadge tree: MPPSolar, Mecer, Effekta, Easun, MUST, SKYMAX and local brands | **unverified**, documented family protocol, writes enabled |
| `srne-mppt` | SRNE MPPT charge controllers, and the controller half of the HF hybrids | **unverified** — but from the **vendor's own** protocol document ([catalog](../../catalog/srne-mppt.yaml)) |
| `pylontech-console` | Pylontech and Dyness lithium banks, via the read-only console port | **unverified** ([catalog](../../catalog/pylontech-console.yaml)) |
| `litharv-4k2` | Litharv 4.2 kW / 24 V (Lagos-built) | **unverified** — a PIP *hypothesis*, writes disabled ([catalog](../../catalog/litharv-4k2-24.yaml)) |
| `modbus-reference` | — | `reference` — the shape of a Modbus profile, and the test fixture |

### Wanted, and deliberately absent

Shipping invented register numbers under a real vendor's name would look authoritative and be
wrong, which is worse than shipping nothing. These are the gaps worth closing, in order of how
much of this market they unlock:

- **Growatt SPF / SPH off-grid and hybrid.** Very widely sold here. The grid-tied MIN/MAC/MAX
  map is public, but the SPF series uses a completely different one to carry battery SoC and
  off-grid loads, and that document was not obtainable. Needs the vendor's *SPF* protocol PDF.
- **Felicity Solar** inverters and their lithium batteries. No protocol document found at all.
  Some models are PIP-family — try `voltronic-axpert` with `--probe` first.
- **Luminous** hybrids. Popular, but no open local protocol surfaced; likely a gate FAIL, which
  is itself worth recording in the catalog once confirmed.
- **Deye three-phase (SG04LP3 / SG05LP3).** Same vendor, different addresses. A fork of the
  single-phase profile with the LP3 map, not a conditional inside it.
- **JK / Seplos BMS** over Modbus, for the DIY-pack half of the storage market.
