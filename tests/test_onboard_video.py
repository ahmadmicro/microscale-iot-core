"""Camera-site onboarding: the WireGuard + relay config one `--video-index` produces, and the
cloud nginx guards the remote video path depends on."""
import base64
import sys

import pytest

from conftest import ROOT

sys.path.insert(0, str(ROOT / "tools"))
from onboard_site import video_config, write_video  # noqa: E402


def _cfg(index=7):
    return video_config("acme-lagos", index, domain="iot.example.com", server_pubkey="SRV=")


def test_slot_sets_address_port_and_candidate_together():
    cfg = _cfg(7)
    assert cfg["edge_ip"] == "10.77.0.7"
    assert cfg["port"] == "20007"
    assert cfg["candidate"] == "iot.example.com:20007"
    assert cfg["sites_map"] == "acme-lagos 10.77.0.7:1984;\n"
    assert "listen 20007;" in cfg["stream_conf"] and "listen 20007 udp;" in cfg["stream_conf"]
    assert cfg["stream_conf"].count("proxy_pass 10.77.0.7:8555;") == 2


@pytest.mark.parametrize("index", [0, 1, 64])
def test_slot_outside_the_published_range_is_refused(index):
    with pytest.raises(SystemExit):
        _cfg(index)


def test_edge_tunnel_admits_only_the_cloud():
    """AllowedIPs is the edge's firewall for the tunnel: the cloud host and nothing else."""
    edge = _cfg()["edge_wg"]
    assert "AllowedIPs = 10.77.0.1/32" in edge
    assert "PersistentKeepalive" in edge          # carrier NAT drops idle mappings


def test_generated_key_pair_is_a_real_wireguard_pair():
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    cfg = _cfg()
    private = next(l.split(" = ", 1)[1] for l in cfg["edge_wg"].splitlines()
                   if l.startswith("PrivateKey"))
    public = next(l.split(" = ", 1)[1] for l in cfg["cloud_peer"].splitlines()
                  if l.startswith("PublicKey"))
    derived = X25519PrivateKey.from_private_bytes(base64.b64decode(private)).public_key()
    assert base64.b64encode(derived.public_bytes(Encoding.Raw, PublicFormat.Raw)).decode() == public


def test_write_video_lands_where_nginx_includes_it(tmp_path):
    write_video("acme-lagos", _cfg(), tmp_path)
    assert (tmp_path / "sites" / "acme-lagos.map").read_text().startswith("acme-lagos ")
    assert (tmp_path / "streams" / "acme-lagos.conf").exists()


@pytest.mark.parametrize("template", ["templates", "templates-https"])
def test_cloud_video_route_keeps_its_guards(template):
    """Each guard is a hole if it goes: method, bare stream name, token, no token forwarded."""
    conf = (ROOT / "deploy" / "cloud" / "nginx" / template / "default.conf.template").read_text()
    route = conf[conf.index("location ~ ^/video/"):]
    route = route[:route.index("\n    }\n")]
    assert "limit_except POST" in route
    assert '$arg_src !~ "^[A-Za-z0-9_-]+$"' in route
    assert "auth_request /_authz;" in route
    assert 'proxy_set_header Authorization "";' in route
    assert "default 127.0.0.1:9;" in conf          # unknown site: refused AFTER the token check


def test_edge_gateway_exposes_only_signalling():
    conf = (ROOT / "deploy" / "edge" / "video-gateway.conf").read_text()
    assert "location = /api/webrtc" in conf
    assert '$arg_src !~ "^[A-Za-z0-9_-]+$"' in conf
    assert "location / { return 404; }" in conf
