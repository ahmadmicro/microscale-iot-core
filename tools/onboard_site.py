"""Onboard a client site to the cloud service: mint its credentials and build its dashboard.

One command per new client — the repeatable half of docs/cloud-hosting.md.

    python tools/onboard_site.py acme-lagos --spec sites/acme-lagos.yaml \
        --theme dashboard/themes/acme.yaml --domain iot.example.com

Writes deploy/cloud/dashboards/<site>/ (served at https://<domain>/s/<site>/) and prints the
credentials to hand over: the edge-gateway token, the operator link, and the viewer link.
Nothing is stored — re-run to reissue. Requires JWT_SECRET in the environment or --secret.

Camera sites add `--video-index N --vpn-server-pubkey <cloud wg public key>`. N (2-63) is the
site's slot: WireGuard address 10.77.0.N and media port 20000+N. Writes the site's nginx
route (deploy/cloud/video/sites/<site>.map) and media relay (video/streams/<site>.conf), and
prints the edge box's wg0.conf — with a freshly generated key — plus the peer stanza for the
cloud host. Re-running reissues the edge key, so replace both halves together.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from build_dashboard import build  # noqa: E402
from mint_token import acl_for  # noqa: E402


def mint(role: str, site: str, secret: str, days: int, device: str | None = None) -> str:
    import time

    import jwt
    name = f"{site}.{device}" if device else f"{role}.{site}"
    return jwt.encode({"username": name, "acl": acl_for(role, site, device),
                       "iat": int(time.time()), "exp": int(time.time()) + days * 86400},
                      secret, algorithm="HS256")


VPN_NET = "10.77.0"           # cloud is .1; camera site N is .N
VIDEO_PORT_BASE = 20000       # site N's WebRTC media relay listens on 20000+N


def wg_keypair() -> tuple[str, str]:
    """A WireGuard (Curve25519) keypair, base64 — the same thing `wg genkey | wg pubkey`
    prints, without needing wireguard-tools on the machine that onboards."""
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    raw = serialization.Encoding.Raw
    key = X25519PrivateKey.generate()
    private = key.private_bytes(raw, serialization.PrivateFormat.Raw,
                                serialization.NoEncryption())
    public = key.public_key().public_bytes(raw, serialization.PublicFormat.Raw)
    return base64.b64encode(private).decode(), base64.b64encode(public).decode()


def video_config(site: str, index: int, *, domain: str, server_pubkey: str,
                 vpn_endpoint: str | None = None) -> dict[str, str]:
    """Everything one camera site needs on both ends of the tunnel, as file contents."""
    if not 2 <= index <= 63:
        raise SystemExit("--video-index must be 2-63 (10.77.0.1 is the cloud; the published "
                         "media range is 20002-20063 unless VIDEO_PORTS is widened)")
    edge_ip, port = f"{VPN_NET}.{index}", VIDEO_PORT_BASE + index
    private, public = wg_keypair()
    return {
        "edge_ip": edge_ip,
        "port": str(port),
        "sites_map": f"{site} {edge_ip}:1984;\n",
        "stream_conf": (
            f"# {site} — WebRTC media relay to its edge go2rtc over WireGuard\n"
            f"server {{ listen {port};     proxy_pass {edge_ip}:8555; }}\n"
            f"server {{ listen {port} udp; proxy_pass {edge_ip}:8555; proxy_timeout 60s; }}\n"),
        "edge_wg": (
            f"# /etc/wireguard/wg0.conf on {site}'s edge box — then: systemctl enable --now wg-quick@wg0\n"
            f"[Interface]\nPrivateKey = {private}\nAddress = {edge_ip}/32\n\n"
            f"[Peer]\n# the cloud host — the ONLY peer, so nothing else can reach go2rtc over this\n"
            f"PublicKey = {server_pubkey}\nEndpoint = {vpn_endpoint or f'{domain}:51820'}\n"
            f"AllowedIPs = {VPN_NET}.1/32\n"
            f"PersistentKeepalive = 25   # holds the carrier-NAT mapping open from the inside\n"),
        "cloud_peer": (
            f"[Peer]\n# {site}\nPublicKey = {public}\nAllowedIPs = {edge_ip}/32\n"),
        "candidate": f"{domain}:{port}",
    }


def write_video(site: str, cfg: dict[str, str], video_dir: Path) -> None:
    (video_dir / "sites").mkdir(parents=True, exist_ok=True)
    (video_dir / "streams").mkdir(parents=True, exist_ok=True)
    (video_dir / "sites" / f"{site}.map").write_text(cfg["sites_map"])
    (video_dir / "streams" / f"{site}.conf").write_text(cfg["stream_conf"])


def main() -> None:
    ap = argparse.ArgumentParser(description="Onboard a site to the Microscale cloud")
    ap.add_argument("site")
    ap.add_argument("--spec", type=Path, required=True, help="dashboard authoring YAML")
    ap.add_argument("--theme", type=Path, help="client branding YAML")
    ap.add_argument("--domain", required=True, help="the service domain, e.g. iot.example.com")
    ap.add_argument("--base-url", help="public base URL if it isn't https://<domain> "
                                       "(e.g. http://localhost:8880 during local evaluation)")
    ap.add_argument("--secret", default=os.environ.get("JWT_SECRET"),
                    help="broker JWT secret (default: $JWT_SECRET)")
    ap.add_argument("--edge-days", type=int, default=365)
    ap.add_argument("--dash-days", type=int, default=30)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "deploy" / "cloud" / "dashboards")
    ap.add_argument("--video-index", type=int,
                    help="camera site slot N (2-63): WireGuard 10.77.0.N, media port 20000+N")
    ap.add_argument("--vpn-server-pubkey", help="the cloud host's WireGuard public key")
    ap.add_argument("--vpn-endpoint", help="WireGuard endpoint if not <domain>:51820")
    ap.add_argument("--video-dir", type=Path, default=ROOT / "deploy" / "cloud" / "video")
    args = ap.parse_args()
    if not args.secret:
        raise SystemExit("no JWT secret: pass --secret or set JWT_SECRET")
    if args.video_index is not None and not args.vpn_server_pubkey:
        raise SystemExit("--video-index needs --vpn-server-pubkey (`wg show wg0 public-key` "
                         "on the cloud host)")

    out = args.out_dir / args.site
    build(args.spec, args.theme, out)          # validates against the frozen registry

    edge = mint("edge", args.site, args.secret, args.edge_days)
    dash = mint("dashboard", args.site, args.secret, args.dash_days)
    base = f"{args.base_url or f'https://{args.domain}'}/s/{args.site}/"

    print(f"\n=== {args.site} onboarded ===")
    print(f"dashboard built:  {out}")
    print(f"\nEDGE GATEWAY token (expires in {args.edge_days}d) — MQTT password on the site box:")
    print(f"  {edge}")
    print(f"\nOPERATOR link (expires in {args.dash_days}d):\n  {base}?token={dash}")
    print(f"\nVIEWER link (read-only):\n  {base}?role=viewer&token={dash}")
    print("\nThe token is remembered by the browser after first open — send the link once, "
          "over a private channel. Reissue by re-running this command.")

    if args.video_index is not None:
        video = video_config(args.site, args.video_index, domain=args.domain,
                             server_pubkey=args.vpn_server_pubkey,
                             vpn_endpoint=args.vpn_endpoint)
        write_video(args.site, video, args.video_dir)
        print(f"\n=== cameras: slot {args.video_index} — {video['edge_ip']}, media port "
              f"{video['port']} ===")
        print(f"nginx routes written under {args.video_dir} — `./deploy.sh restart nginx` "
              "to load them")
        print("\nEDGE BOX — WireGuard (contains a private key: deliver it like a token):\n")
        print(video["edge_wg"])
        print("CLOUD HOST — append to /etc/wireguard/wg0.conf, then `wg syncconf wg0 "
              "<(wg-quick strip wg0)`:\n")
        print(video["cloud_peer"])
        print("EDGE BOX — deploy/edge/.env:")
        print(f"  EDGE_VPN_IP={video['edge_ip']}")
        print(f"  FRIGATE_WEBRTC_CANDIDATE={video['candidate']}")
        print(f"\nDashboard spec — `video: https://{args.domain}/video/{args.site}`")


if __name__ == "__main__":
    main()
