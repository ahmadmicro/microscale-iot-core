"""Put a new hub into stock (docs/hub.md "Claiming a hub"): run at the bench, once per hub.

    python tools/stock_hub.py --config-dir /Volumes/HUB/microscale/deploy/hub/config \\
        --note "Pi 4 + ZB-GW04 + H2" [--api https://iot.microscale.net/api]

    # a card flashed with the hub image (deploy/hub/image): its FAT boot partition, mounted
    python tools/stock_hub.py --boot-dir /Volumes/bootfs --note "Pi 4 + ZB-GW04"

The provisioning token comes from PROVISION_TOKEN or --token-file. It writes the hub's factory
secret to <config-dir>/factory.json (mode 600: the hub reads it, nobody else needs it) and
prints what goes on the label: the serial and the claim code. Neither the secret nor the code
can be shown again; a lost label means releasing the hub and stocking it afresh.

With --boot-dir, factory.json goes on the card's boot partition (FAT: no file modes there). The
hub's boot service moves it to deploy/hub/config/ (root only, mode 600) on its first start and
deletes it from the boot partition (hub/firstboot.py).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk"))

from iotcore.hub import urllib_http  # noqa: E402


def check_boot_dir(boot: Path) -> None:
    """A mounted boot partition of a card written with the hub image, not some other folder."""
    if not boot.is_dir():
        raise SystemExit(f"{boot} is not a folder: mount the card's boot partition (bootfs) and give its path")
    if not ((boot / "config.txt").exists() and (boot / "cmdline.txt").exists()):
        raise SystemExit(f"{boot} is not a Raspberry Pi boot partition (no config.txt and cmdline.txt)")
    if not (boot / "microscale-hub.txt").exists():
        raise SystemExit(f"{boot} is a Pi card but not written with the Microscale hub image "
                         "(no microscale-hub.txt): flash the hub image first")


def stock(api: str, token: str, config_dir: Path, note: str | None = None, serial: str | None = None,
          http=urllib_http, boot_dir: Path | None = None) -> dict:  # noqa: ANN001
    if boot_dir is not None:
        check_boot_dir(boot_dir)
        config_dir = boot_dir
    target = config_dir / "factory.json"
    if target.exists():
        raise SystemExit(f"{target} exists: this card already belongs to a hub")
    body = {k: v for k, v in (("note", note), ("serial", serial)) if v}
    status, reply = http("POST", f"{api.rstrip('/')}/hubs/stock", body, {"Authorization": f"Bearer {token}"})
    if status != 201:
        raise SystemExit(f"the API refused: {status} {reply}")
    config_dir.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps({"serial": reply["serial"], "secret": reply["secret"]}) + "\n")
    tmp.chmod(0o600)
    tmp.replace(target)
    return {"serial": reply["serial"], "code": reply["code"], "factory_file": str(target)}


def main() -> None:
    ap = argparse.ArgumentParser(description="Put a new hub into stock")
    ap.add_argument("--api", default="https://iot.microscale.net/api")
    ap.add_argument("--token-file", type=Path)
    where = ap.add_mutually_exclusive_group(required=True)
    where.add_argument("--config-dir", type=Path, help="the hub card's deploy/hub/config (a hand-installed hub)")
    where.add_argument("--boot-dir", type=Path,
                       help="the mounted boot partition of a card written with the hub image")
    ap.add_argument("--note")
    ap.add_argument("--serial")
    args = ap.parse_args()
    token = os.environ.get("PROVISION_TOKEN") or (args.token_file.read_text().strip() if args.token_file else "")
    if not token:
        raise SystemExit("set PROVISION_TOKEN or pass --token-file")
    if args.boot_dir is not None:
        check_boot_dir(args.boot_dir)                 # before the API makes a hub for nothing
    got = stock(args.api, token, args.config_dir, args.note, args.serial, boot_dir=args.boot_dir)
    print(f"Hub {got['serial']} is in stock; its factory secret is on the card ({got['factory_file']}).")
    print("\nFor the label:")
    print(f"  Hub   {got['serial']}")
    print(f"  Code  {got['code']}")
    print("\nThe code is shown only now: print the label before you close this window.")


if __name__ == "__main__":
    main()
