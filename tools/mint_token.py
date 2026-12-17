"""
Mint JWT credentials for the EMQX production broker (deploy/emqx/).

The token IS the credential: EMQX validates the signature (shared HMAC secret) and
enforces the embedded `acl` claim as a per-client topic whitelist — no broker-side
user database to manage. Anything not in the whitelist is denied (authorization
no_match=deny).

Roles:
  device    — a field device/adapter: publishes only its own subtree, subscribes only
              its own /cmd topics.
  hub       — a radio hub (Zigbee/Thread/LoRa/Home Assistant): the device scope for itself
              and for each child it publishes for (--children). Hubs normally get this from
              their hub key (historian/provision.py), which keeps the child list current.
  edge      — an edge-gateway bridge process: full ms/<site>/# plus the native device
              namespaces it translates (tele/stat/cmnd for Tasmota, zigbee2mqtt/#).
  dashboard — a viewer: reads the whole site, writes only /cmd topics.
  service   — platform-internal (the historian sink): reads every site, writes nothing.

Usage:
  python tools/mint_token.py device    --site acme-lagos --device plug-01 --secret $S
  python tools/mint_token.py edge      --site acme-lagos --secret $S
  python tools/mint_token.py dashboard --site acme-lagos --secret $S [--days 30]

Pass the output as the MQTT *password* (username: anything readable, e.g. the role).
"""
from __future__ import annotations

import argparse
import os
import time

import jwt


def acl_for(role: str, site: str, device: str | None, children: list[str] | None = None) -> dict:
    if role == "hub":
        if not device:
            raise SystemExit("--device is required for role 'hub'")
        ids = [device, *(children or [])]
        return {"pub": [f"ms/{site}/{d}/#" for d in ids],
                "sub": [f"ms/{site}/{d}/+/+/cmd" for d in ids]}
    if role == "device":
        if not device:
            raise SystemExit("--device is required for role 'device'")
        return {
            "pub": [f"ms/{site}/{device}/#"],
            "sub": [f"ms/{site}/{device}/+/+/cmd"],
        }
    if role == "edge":
        return {
            "pub": [f"ms/{site}/#", "cmnd/#", "zigbee2mqtt/+/set"],
            "sub": [f"ms/{site}/#", "tele/#", "stat/#", "zigbee2mqtt/#"],
        }
    if role == "dashboard":
        return {
            "pub": [f"ms/{site}/+/+/+/cmd"],
            "sub": [f"ms/{site}/#"],
        }
    if role == "service":
        # platform-internal consumers (the historian sink): read EVERY site, write nothing
        return {"pub": [], "sub": ["ms/#"]}
    raise SystemExit(f"unknown role {role!r}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Mint an EMQX JWT credential")
    ap.add_argument("role", choices=["device", "hub", "edge", "dashboard", "service"])
    ap.add_argument("--site", default="-", help="site id (not used by the service role)")
    ap.add_argument("--device", help="device_id (device and hub roles)")
    ap.add_argument("--children", default="", help="hub role: comma-separated child device ids")
    ap.add_argument("--secret", default=os.environ.get("JWT_SECRET"),
                    help="the broker's JWT HMAC secret (default: $JWT_SECRET, which keeps "
                         "it out of the command line where ps can read it)")
    ap.add_argument("--days", type=int, default=365, help="token lifetime (default 365)")
    args = ap.parse_args()
    if not args.secret:
        raise SystemExit("no JWT secret: pass --secret or set JWT_SECRET")

    name = f"{args.site}.{args.device}" if args.device else f"{args.role}.{args.site}"
    claims = {
        "username": name,
        "acl": acl_for(args.role, args.site, args.device,
                       [c for c in args.children.split(",") if c]),
        "iat": int(time.time()),
        "exp": int(time.time()) + args.days * 86400,
    }
    print(jwt.encode(claims, args.secret, algorithm="HS256"))


if __name__ == "__main__":
    main()
