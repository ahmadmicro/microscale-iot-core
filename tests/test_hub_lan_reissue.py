"""The LAN dashboard link and a re-flashed card (docs/hub.md): the hub tells the cloud where its
LAN dashboard is, Forge lists it; a hub whose card was re-flashed gets a new factory secret and
keeps its serial, its site and its children. Against the REAL provisioning API on a throwaway
Postgres (as in test_device_keys.py)."""
import sys

from conftest import ROOT
from test_device_keys import AUTH, client, dsn  # noqa: F401 — fixtures: the API on Postgres

sys.path.insert(0, str(ROOT))


def _claimed_hub(client, site="shop-a"):  # noqa: F811
    hub = client.post("/hubs/stock", json={"note": "Pi 4"}, headers=AUTH).json()
    assert client.post("/hubs/claim", json={"code": hub["code"], "site": site}, headers=AUTH).status_code == 200
    key = client.post("/hub/claim", json={"serial": hub["serial"], "secret": hub["secret"]}).json()["key"]
    tok = client.post("/token", json={"key": key}).json()["token"]
    return hub, key, {"Authorization": f"Bearer {tok}"}


def test_the_hub_reports_its_lan_dashboard_and_forge_lists_it(client):  # noqa: F811
    hub, _key, bearer = _claimed_hub(client)
    serial = hub["serial"]
    assert client.get("/hubs/shop-a/lan", headers=AUTH).json() == []
    r = client.put("/hub/lan", json={"host": serial, "addresses": ["192.168.1.23", "not-an-ip", "::1"],
                                     "code": "abcDEF123_-x"}, headers=bearer)
    assert r.status_code == 200 and r.json()["host"] == f"{serial}.local"
    assert r.json()["addresses"] == ["192.168.1.23"]
    rows = client.get("/hubs/shop-a/lan", headers=AUTH).json()
    assert [(x["hub"], x["host"], x["addresses"], x["code"]) for x in rows] == \
        [(serial, f"{serial}.local", ["192.168.1.23"], "abcDEF123_-x")]
    # again, changed: one row, updated
    client.put("/hub/lan", json={"host": f"{serial}.local", "addresses": ["10.0.0.5"], "code": "abcDEF123_-x"},
               headers=bearer)
    assert [x["addresses"] for x in client.get("/hubs/shop-a/lan", headers=AUTH).json()] == [["10.0.0.5"]]

    assert client.put("/hub/lan", json={"host": "bad host!"}, headers=bearer).status_code == 422
    assert client.put("/hub/lan", json={"code": "has spaces in it"}, headers=bearer).status_code == 422
    assert client.put("/hub/lan", json={"host": "x"}).status_code == 401                  # the hub only
    assert client.get("/hubs/shop-a/lan").status_code == 401                              # provisioner only
    assert client.get("/hubs/shop-b/lan", headers=AUTH).json() == []

    # released: the link is gone with it
    assert client.delete(f"/hubs/stock/{serial}/claim", headers=AUTH).status_code == 200
    assert client.get("/hubs/shop-a/lan", headers=AUTH).json() == []


def test_a_reflashed_card_gets_a_new_factory_secret_and_keeps_its_site(client):  # noqa: F811
    hub, key, bearer = _claimed_hub(client)
    serial, old_secret = hub["serial"], hub["secret"]
    r = client.post("/hub/children", json={"radio": "zigbee", "address": "0x00124b0001020304"}, headers=bearer)
    assert r.status_code == 201
    child = r.json()["child"]
    client.put("/hub/lan", json={"host": serial, "addresses": ["192.168.1.23"], "code": "abcdef"}, headers=bearer)
    # the old card has used its key: its secret cannot mint another
    assert client.post("/hub/claim", json={"serial": serial, "secret": old_secret}).status_code == 409

    assert client.post(f"/hubs/stock/{serial}/reissue", json={"site": "shop-a"}).status_code == 401
    assert client.post(f"/hubs/stock/{serial}/reissue", json={"site": "shop-b"}, headers=AUTH).status_code == 404
    assert client.post("/hubs/stock/hub-nosuch/reissue", json={"site": "shop-a"}, headers=AUTH).status_code == 404
    r = client.post(f"/hubs/stock/{serial}/reissue", json={"site": "shop-a"}, headers=AUTH)
    assert r.status_code == 200
    new_secret = r.json()["secret"]
    assert r.json()["serial"] == serial and new_secret.startswith("msf_") and new_secret != old_secret

    assert client.post("/token", json={"key": key}).status_code == 401                   # old key revoked
    assert client.get("/hubs/shop-a/lan", headers=AUTH).json() == []                      # stale link gone
    assert client.post("/hub/claim", json={"serial": serial, "secret": old_secret}).status_code == 401
    got = client.post("/hub/claim", json={"serial": serial, "secret": new_secret})
    assert got.status_code == 200 and (got.json()["site"], got.json()["device"]) == ("shop-a", serial)
    tok = client.post("/token", json={"key": got.json()["key"]})
    assert tok.status_code == 200 and child in tok.json()["children"]                   # children kept
    stock = client.get(f"/hubs/stock/{serial}", headers=AUTH).json()
    assert stock["site"] == "shop-a" and stock["claimed_at"]                              # still claimed
    # the label's code still belongs to this site
    claim = client.post("/hubs/claim", json={"code": hub["code"], "site": "shop-a"}, headers=AUTH).json()
    assert claim["already"] is True
