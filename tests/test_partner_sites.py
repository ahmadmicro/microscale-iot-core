"""Partner sites (docs/hub.md "Partners"): an installer makes a site, claims a hub into it and
hands it over with a code; the site keeps its name, so the hub's key keeps working. Against the
REAL provisioning API on a throwaway Postgres (as in test_device_keys.py)."""
import psycopg

from test_device_keys import AUTH, client, dsn  # noqa: F401 — fixtures: the API on Postgres

PARTNER, CUSTOMER, OTHER = "forge:cust_partner", "forge:cust_customer", "forge:cust_other"


def _site(client, label="Adeola's farm"):  # noqa: F811
    r = client.post("/sites", json={"owner": PARTNER, "label": label}, headers=AUTH)
    assert r.status_code == 201
    return r.json()


def test_partner_sets_up_and_hands_over(client):  # noqa: F811
    assert client.post("/sites", json={"owner": PARTNER}).status_code == 401      # provisioner only
    assert client.post("/sites", json={"owner": " "}, headers=AUTH).status_code == 422
    site = _site(client)
    name = site["site"]
    assert name.startswith("pt-") and len(name) == 11
    assert (site["owner"], site["partner"], site["handed_over_at"]) == (PARTNER, PARTNER, None)

    # the partner claims a hub into it, and the hub collects its key before the handover
    hub = client.post("/hubs/stock", json={}, headers=AUTH).json()
    assert client.post("/hubs/claim", json={"code": hub["code"], "site": name, "claimed_by": PARTNER},
                       headers=AUTH).status_code == 200
    key = client.post("/hub/claim", json={"serial": hub["serial"], "secret": hub["secret"]}).json()["key"]
    assert client.post("/token", json={"key": key}).status_code == 200

    assert [s["site"] for s in client.get("/sites", params={"partner": PARTNER}, headers=AUTH).json()] == [name]
    assert client.get("/sites", params={"owner": CUSTOMER}, headers=AUTH).json() == []
    assert client.get("/sites", headers=AUTH).status_code == 422
    # not handed over yet: there is no one to remove the partner
    assert client.delete(f"/sites/{name}/partner", headers=AUTH).status_code == 409

    first = client.post(f"/sites/{name}/transfer", json={"by": PARTNER}, headers=AUTH)
    assert first.status_code == 201 and len(first.json()["code"]) == 14
    code = client.post(f"/sites/{name}/transfer", json={"by": PARTNER}, headers=AUTH).json()["code"]
    accept = {"code": first.json()["code"], "owner": CUSTOMER}
    assert client.post("/sites/transfer/accept", json=accept, headers=AUTH).status_code == 404  # replaced
    assert client.post("/sites/transfer/accept", json={**accept, "code": "abc"}, headers=AUTH).status_code == 422

    typed = code.upper().replace("-", " ")
    r = client.post("/sites/transfer/accept", json={"code": typed, "owner": CUSTOMER}, headers=AUTH)
    assert r.status_code == 200
    got = r.json()
    assert (got["site"], got["owner"], got["partner"], got["already"]) == (name, CUSTOMER, PARTNER, False)
    assert got["handed_over_at"]
    # a retry by the same customer is fine, anyone else is refused
    assert client.post("/sites/transfer/accept", json={"code": code, "owner": CUSTOMER},
                       headers=AUTH).json()["already"]
    assert client.post("/sites/transfer/accept", json={"code": code, "owner": OTHER},
                       headers=AUTH).status_code == 409

    # same site name: the hub's key still works, and the customer sees the site
    assert client.post("/token", json={"key": key}).json()["site"] == name
    assert [s["site"] for s in client.get("/sites", params={"owner": CUSTOMER}, headers=AUTH).json()] == [name]
    assert [s["site"] for s in client.get("/sites", params={"partner": PARTNER}, headers=AUTH).json()] == [name]

    # the customer removes the installer
    r = client.delete(f"/sites/{name}/partner", headers=AUTH)
    assert r.status_code == 200 and r.json()["partner"] is None
    assert client.get("/sites", params={"partner": PARTNER}, headers=AUTH).json() == []
    assert client.get(f"/sites/{name}", headers=AUTH).json()["owner"] == CUSTOMER


def test_handover_codes_expire_and_cancel(client, dsn):  # noqa: F811
    name = _site(client)["site"]
    code = client.post(f"/sites/{name}/transfer", json={"by": PARTNER}, headers=AUTH).json()["code"]
    with psycopg.connect(dsn) as c:
        c.execute("UPDATE site_transfers SET expires_at = now() - interval '1 minute' WHERE site=%s", (name,))
    assert client.post("/sites/transfer/accept", json={"code": code, "owner": CUSTOMER},
                       headers=AUTH).status_code == 410

    code = client.post(f"/sites/{name}/transfer", json={"by": PARTNER}, headers=AUTH).json()["code"]
    assert client.delete(f"/sites/{name}/transfer", headers=AUTH).json()["cancelled"] == 1
    assert client.post("/sites/transfer/accept", json={"code": code, "owner": CUSTOMER},
                       headers=AUTH).status_code == 404
    assert client.get(f"/sites/{name}", headers=AUTH).json()["owner"] == PARTNER
    with psycopg.connect(dsn) as c:
        rows = c.execute("SELECT * FROM site_transfers").fetchall()
    assert not any(code in str(v) for row in rows for v in row)            # hashes only


def test_unknown_and_reserved(client):  # noqa: F811
    assert client.get("/sites/pt-nosuch00", headers=AUTH).status_code == 404
    assert client.post("/sites/pt-nosuch00/transfer", json={"by": PARTNER}, headers=AUTH).status_code == 404
    assert client.delete("/sites/pt-nosuch00/partner", headers=AUTH).status_code == 404
    # "sites" can no longer be a site name: it would be shadowed by these routes
    assert client.post("/keys", json={"site": "sites", "device": "x"}, headers=AUTH).status_code == 422


def test_partner_deletes_a_site_never_handed_over(client):  # noqa: F811
    name = _site(client, label="test job")["site"]
    hub = client.post("/hubs/stock", json={}, headers=AUTH).json()
    client.post("/hubs/claim", json={"code": hub["code"], "site": name, "claimed_by": PARTNER}, headers=AUTH)
    hub_key = client.post("/hub/claim", json={"serial": hub["serial"], "secret": hub["secret"]}).json()["key"]
    dev_key = client.post("/keys", json={"site": name, "device": "pump-1"}, headers=AUTH).json()["key"]
    client.post(f"/sites/{name}/transfer", json={"by": PARTNER}, headers=AUTH)

    assert client.delete(f"/sites/{name}").status_code == 401                     # provisioner only
    r = client.delete(f"/sites/{name}", headers=AUTH)
    assert r.status_code == 200
    got = r.json()
    assert (got["deleted"], got["keys_revoked"], got["hubs_released"]) == (True, 2, [hub["serial"]])
    assert client.post("/token", json={"key": hub_key}).status_code == 401
    assert client.post("/token", json={"key": dev_key}).status_code == 401
    assert client.get(f"/sites/{name}", headers=AUTH).status_code == 404
    assert client.get("/sites", params={"partner": PARTNER}, headers=AUTH).json() == []
    assert client.delete(f"/sites/{name}", headers=AUTH).status_code == 404
    # the hub's label code works again, in another site
    other = _site(client)["site"]
    assert client.post("/hubs/claim", json={"code": hub["code"], "site": other}, headers=AUTH).json()["already"] is False


def test_a_handed_over_site_cannot_be_deleted(client):  # noqa: F811
    name = _site(client)["site"]
    code = client.post(f"/sites/{name}/transfer", json={"by": PARTNER}, headers=AUTH).json()["code"]
    client.post("/sites/transfer/accept", json={"code": code, "owner": CUSTOMER}, headers=AUTH)
    assert client.delete(f"/sites/{name}", headers=AUTH).status_code == 409
    assert client.get(f"/sites/{name}", headers=AUTH).json()["owner"] == CUSTOMER
