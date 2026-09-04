"""
Inverter bridge — runs one inverter profile against one physical inverter.

    # publish canonical telemetry from a profiled inverter
    python -m adapters.profile_bridge --profile litharv-4k2 --serial /dev/ttyUSB0 \
        --site habeeb-lagos --device inverter-01

    # same map through an RS-485-to-Ethernet gateway
    python -m adapters.profile_bridge --profile modbus-reference --tcp 192.168.1.50:502 ...

    # validate a profile without any hardware or broker (what CI runs)
    python -m adapters.profile_bridge --profile litharv-4k2 --check

    # ask an unknown inverter what protocol it speaks
    python -m adapters.profile_bridge --probe --serial /dev/ttyUSB0

    # rank every shipped Modbus profile against an unknown device — the fastest route
    # through a market full of badge-engineered brands
    python -m adapters.profile_bridge --identify --serial /dev/ttyUSB0

Adding an inverter is a file in adapters/profiles/, not a module — see the README
there. The rest of the stack only ever sees canonical metrics, so nothing downstream knows or
cares which inverter is installed.
"""
from __future__ import annotations

import argparse
import sys

# allow running from the repo root with the sdk on the path
sys.path.insert(0, "sdk")

from iotcore.profile import (DeviceProfile, ProfileAdapter, ProfileError,  # noqa: E402
                             VoltronicTransport, identify)

# Identification commands, cheapest first. A PIP-family unit answers QPI with its protocol id;
# protocol-18 units want the ^P<len><cmd> form instead.
PROBES = ["QPI", "QID", "QMOD", "^P005QPI", "^P005QID"]


def check(profile: DeviceProfile) -> int:
    print(f"{profile.model}  transport={profile.transport}  status={profile.status}")
    print(f"  {len(profile.reads)} read points, {len(profile.writes)} writable setpoints")
    for spec in profile.reads:
        print(f"    read  {spec.metric:<34} channel={spec.channel}")
    for spec in profile.writes:
        print(f"    write {spec.metric:<34} channel={spec.channel}")
    if not profile.verified:
        print(f"\n  NOT VERIFIED against hardware (status: {profile.status}). Treat every "
              f"value as provisional until it has been read against the inverter's own display.")
    return 0


def identify_device(serial_port: str | None, tcp: str | None) -> int:
    """Point every shipped Modbus profile at an unknown device and rank what fits.

    This is the answer to a market full of badges — itel, Sako, Cworth, Haisic and the rest
    are almost always an OEM platform we already have a profile for. Read-only."""
    results = identify(serial_port=serial_port, tcp=tcp)
    if not results:
        print("no Modbus profiles to try")
        return 1

    print(f"{'profile':<22} {'fit':>6}  {'points':>7}  note")
    for c in results:
        note = c.error or ("" if c.checked else "no registers answered")
        print(f"{c.profile.model:<22} {c.score:>5.0%}  "
              f"{c.plausible:>3}/{c.checked:<3}  {note[:44]}")

    best = results[0]
    if best.score < 0.6 or best.checked < 4:
        print("\nNothing fits well. Either this is a family we have no profile for, or the "
              "serial settings are wrong — each profile was tried at ITS OWN baud rate and "
              "slave id, so a unit on unusual settings answers nobody. Try --probe for the "
              "Voltronic/PIP family, then sweep Modbus by hand.")
        return 1

    print(f"\nBest fit: {best.profile.model} ({best.score:.0%} of {best.checked} points "
          f"physically plausible). Decoded:")
    for (metric, channel), value in sorted(best.readings.items()):
        print(f"    {metric:<34} {channel:<8} {value}")
    print("\nA good fit means these registers returned numbers that look like an inverter. It "
          "does NOT mean the map is right — scaling errors stay plausible. Confirm every "
          "value against the unit's own display at two operating points before trusting it.")
    return 0


def probe(serial_port: str) -> int:
    """Ask an unknown inverter what it is. Read-only: nothing here changes a setting."""
    profile = DeviceProfile(model="probe", transport="voltronic-pip",
                              connection={"baudrate": 2400, "timeout": 1.5})
    transport = VoltronicTransport(profile, serial_port=serial_port)
    answered = False
    for cmd in PROBES:
        fields = transport.query(cmd)
        print(f"  {cmd:<10} -> {' '.join(fields) if fields else '(no answer)'}")
        answered = answered or bool(fields)
    if answered:
        print("\nThis is a Voltronic/PIP-family unit. Write a `transport: voltronic-pip` "
              "profile; the standard QPIGS layout in litharv-4k2.yaml is the starting point.")
    else:
        print("\nNo PIP-family response. Try Modbus next: slave 1 at 9600/4800/19200 8N1, "
              "holding registers 0-200, and confirm every scale against the inverter's LCD.")
    return 0 if answered else 1


def main() -> None:
    ap = argparse.ArgumentParser(description="Profile-driven inverter bridge")
    ap.add_argument("--profile", help="profile name in adapters/profiles/, or a path")
    ap.add_argument("--check", action="store_true",
                    help="validate the profile and print its points; no hardware needed")
    ap.add_argument("--probe", action="store_true",
                    help="ask an unknown inverter what protocol it speaks (read-only)")
    ap.add_argument("--identify", action="store_true",
                    help="try every Modbus profile against an unknown device and rank the "
                         "fit — for the badge-engineered brands (read-only)")
    ap.add_argument("--site")
    ap.add_argument("--device")
    ap.add_argument("--host", default="localhost", help="MQTT broker host")
    ap.add_argument("--broker-url", help="e.g. wss://iot.example.com/mqtt")
    ap.add_argument("--username")
    ap.add_argument("--password", help="device/edge JWT when the broker is EMQX")
    ap.add_argument("--serial", help="serial device, e.g. /dev/ttyUSB0")
    ap.add_argument("--tcp", help="Modbus TCP endpoint host:port")
    ap.add_argument("--unit", type=int, help="Modbus slave id (profile default otherwise)")
    ap.add_argument("--interval", type=float, default=5.0, help="poll seconds")
    ap.add_argument("--spool-dir", help="disk store-and-forward directory (edge mode)")
    args = ap.parse_args()

    if args.probe:
        if not args.serial:
            ap.error("--probe needs --serial")
        raise SystemExit(probe(args.serial))

    if args.identify:
        if not (args.serial or args.tcp):
            ap.error("--identify needs --serial or --tcp")
        raise SystemExit(identify_device(args.serial, args.tcp))

    if not args.profile:
        ap.error("--profile is required (or use --probe / --identify)")
    try:
        profile = DeviceProfile.load(args.profile)
    except ProfileError as exc:
        print(f"profile error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None

    if args.check:
        raise SystemExit(check(profile))

    if not (args.site and args.device):
        ap.error("--site and --device are required to run")
    if not (args.serial or args.tcp):
        ap.error("pass --serial or --tcp")
    if not profile.verified:
        print(f"WARNING: profile {profile.model} is status={profile.status} — its values have "
              f"not been confirmed against hardware.", file=sys.stderr)

    ProfileAdapter.poll_interval = args.interval
    ProfileAdapter(
        profile, serial_port=args.serial, tcp=args.tcp, unit=args.unit,
        site=args.site, device_id=args.device, host=args.host,
        broker_url=args.broker_url, username=args.username, password=args.password,
        spool_dir=args.spool_dir,
    ).run()


if __name__ == "__main__":
    main()
