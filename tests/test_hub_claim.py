"""Claiming a hub (docs/hub.md): stocked at the bench with a serial, a factory secret and a claim
code; claimed into a site by the code; the hub collects its key with its secret, once per claim.
Against the REAL provisioning API on a throwaway Postgres (as in test_device_keys.py)."""
import json
import socket
import sys

import pytest

from conftest import ROOT
from test_device_keys import AUTH, client, dsn  # noqa: F401 — fixtures: the API on Postgres

sys.path.insert(0, str(ROOT))

from hub.cloud_link import CloudLink  # noqa: E402
from tools.stock_hub import stock  # noqa: E402

API = "http://api.test"


def _http(api_client):
    def http(method, url, body, headers):
        r = api_client.request(method, url[len(API):], json=body, headers=headers)
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, None
    return http


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_stock_claim_collect_release(client):  # noqa: F811
    r = client.post("/hubs/stock", json={"note": "Pi 4 + ZB-GW04"}, headers=AUTH)
    assert r.status_code == 201
    hub = r.json()
    serial, secret, code = hub["serial"], hub["secret"], hub["code"]
    assert serial.startswith("hub-") and len(code) == 14
    assert client.post("/hubs/stock", json={}).status_code == 401             # provisioner only

    collect = {"serial": serial, "secret": secret}
    assert client.post("/hub/claim", json=collect).status_code == 202         # not claimed yet
    assert client.post("/hub/claim", json={**collect, "secret": "msf_wrong"}).status_code == 401
    assert client.post("/hub/claim", json={"serial": "hub-nosuch", "secret": secret}).status_code == 401

    # the code as typed off the label: any case, spaces for dashes
    assert client.post("/hubs/claim", json={"code": "zzzz-zzzz-zzzz", "site": "shop-a"},
                       headers=AUTH).status_code == 404
    typed = code.upper().replace("-", " ")
    r = client.post("/hubs/claim", json={"code": typed, "site": "shop-a", "claimed_by": "forge:acct1"},
                    headers=AUTH)
    assert r.status_code == 200 and r.json() == {"site": "shop-a", "hub": serial, "already": False}
    waiting = client.get("/hubs/stock", params={"site": "shop-a"}, headers=AUTH).json()
    assert [(h["serial"], h["key_sent_at"]) for h in waiting] == [(serial, None)]
    assert client.post("/hubs/claim", json={"code": code, "site": "shop-a"}, headers=AUTH).json()["already"]
    assert client.post("/hubs/claim", json={"code": code, "site": "shop-b"}, headers=AUTH).status_code == 409

    r = client.post("/hub/claim", json=collect)
    assert r.status_code == 200
    got = r.json()
    assert (got["site"], got["device"], got["role"]) == ("shop-a", serial, "hub")
    # the reply was lost: asking again while that key is unused gives a new one
    again = client.post("/hub/claim", json=collect).json()
    assert again["key"] != got["key"]
    assert client.post("/token", json={"key": got["key"]}).status_code == 401  # the first is revoked
    tok = client.post("/token", json={"key": again["key"]})
    assert tok.status_code == 200 and tok.json()["role"] == "hub"
    # once used, the secret cannot mint another: revoking the key really cuts the hub off
    assert client.post("/hub/claim", json=collect).status_code == 409
    assert client.delete(f"/keys/shop-a/{serial}", headers=AUTH).status_code == 200
    assert client.post("/hub/claim", json=collect).status_code == 409

    listed = client.get("/hubs/stock", params={"site": "shop-a"}, headers=AUTH)
    assert listed.status_code == 200 and [h["serial"] for h in listed.json()] == [serial]
    assert listed.json()[0]["key_sent_at"]
    assert client.get("/hubs/stock", params={"site": "shop-b"}, headers=AUTH).json() == []
    assert client.get("/hubs/stock", params={"site": "shop-a"}).status_code == 401
    status = client.get(f"/hubs/stock/{serial}", headers=AUTH).json()
    assert status["site"] == "shop-a" and status["claimed_by"] == "forge:acct1" and status["key_sent_at"]

    # released (sold on): children forgotten, the code claimable again elsewhere
    tok = client.post("/hub/claim", json=collect)
    assert tok.status_code == 409
    r = client.delete(f"/hubs/stock/{serial}/claim", headers=AUTH)
    assert r.status_code == 200 and r.json()["site"] == "shop-a"
    assert client.post("/hub/claim", json=collect).status_code == 202
    assert client.post("/hubs/claim", json={"code": code, "site": "shop-b"}, headers=AUTH).status_code == 200
    got_b = client.post("/hub/claim", json=collect).json()
    assert got_b["site"] == "shop-b"
    assert client.delete(f"/hubs/stock/{serial}/claim", headers=AUTH).status_code == 200
    assert client.delete(f"/hubs/stock/{serial}/claim", headers=AUTH).status_code == 404


def test_claim_refuses_a_site_that_already_has_that_device(client):  # noqa: F811
    hub = client.post("/hubs/stock", json={"serial": "hub-clash1"}, headers=AUTH).json()
    assert client.post("/keys", json={"site": "shop-c", "device": "hub-clash1"}, headers=AUTH).status_code == 201
    r = client.post("/hubs/claim", json={"code": hub["code"], "site": "shop-c"}, headers=AUTH)
    assert r.status_code == 409 and "already has a device" in r.json()["detail"]
    assert client.post("/hubs/stock", json={"serial": "hub-clash1"}, headers=AUTH).status_code == 409


def test_the_hub_collects_its_key_once_claimed(client, tmp_path):  # noqa: F811
    now = [1000.0]
    got = stock(API, "prov-token-for-tests", tmp_path / "config", note="bench", http=_http(client))
    factory = tmp_path / "config" / "factory.json"
    assert factory.stat().st_mode & 0o077 == 0
    assert "secret" in json.loads(factory.read_text()) and "code" not in json.loads(factory.read_text())
    with pytest.raises(SystemExit, match="already belongs"):
        stock(API, "prov-token-for-tests", tmp_path / "config", http=_http(client))

    key_file = tmp_path / "config" / "hub.key"
    dead = f"mqtt://127.0.0.1:{_free_port()}"                                 # no broker: not needed here
    link = CloudLink({
        "hub": {"api": API, "key_file": str(key_file), "factory_file": str(factory)},
        "cloud_broker": {"url": dead}, "local_broker": {"url": dead, "password": "pw"},
        "local_api": {"listen": f"127.0.0.1:{_free_port()}", "key": "k"},
        "state_dir": str(tmp_path / "state")}, http=_http(client), clock=lambda: now[0])
    try:
        link.tick()
        assert link.claim_state == "waiting" and link.session is None
        status, reply = link.local_token()
        assert status == 503 and "not claimed" in reply["detail"]

        assert client.post("/hubs/claim", json={"code": got["code"], "site": "shop-d"}, headers=AUTH).status_code == 200
        link.tick()                                                           # too soon to ask again
        assert link.session is None
        now[0] += 31
        link.tick()
        assert link.claim_state == "claimed"
        assert key_file.read_text().startswith("msk_") and key_file.stat().st_mode & 0o077 == 0
        assert (link.site, link.hub_id) == ("shop-d", got["serial"])
        assert link.health()["claim"] == "claimed"

        # released and claimed into another site: the old key is refused, the hub asks again
        assert client.delete(f"/hubs/stock/{got['serial']}/claim", headers=AUTH).status_code == 200
        assert client.post("/hubs/claim", json={"code": got["code"], "site": "shop-e"}, headers=AUTH).status_code == 200
        now[0] += 86400                                                       # past the token's renewal
        old_key = key_file.read_text()
        link.tick()                       # login refused (401) -> it asks with its factory secret
        assert key_file.read_text() != old_key
        assert link.claim_state == "claimed" and not link.session.revoked
        link.tick()
        assert link.site == "shop-e"
    finally:
        link.stop()
