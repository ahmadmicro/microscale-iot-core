"""Device keys: issue -> exchange for a short-lived broker JWT -> revoke, against a real
Postgres. Uses TEST_PG_DSN if set; otherwise starts a throwaway cluster with initdb (skips
when Postgres binaries are not installed)."""
import os
import shutil
import socket
import subprocess
import sys
import time

import pytest

psycopg = pytest.importorskip("psycopg")
fastapi = pytest.importorskip("fastapi")
jwt = pytest.importorskip("jwt")

from conftest import ROOT  # noqa: E402

SECRET = "test-secret-0123456789abcdef0123456789abcdef"
PROV = "prov-token-for-tests"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture(scope="module")
def dsn(tmp_path_factory):
    if os.environ.get("TEST_PG_DSN"):
        yield os.environ["TEST_PG_DSN"]
        return
    initdb, pg_ctl = shutil.which("initdb"), shutil.which("pg_ctl")
    if not (initdb and pg_ctl):
        pytest.skip("no TEST_PG_DSN and no local Postgres binaries")
    data = tmp_path_factory.mktemp("pg")
    subprocess.run([initdb, "-D", str(data), "-U", "postgres", "-A", "trust"],
                   check=True, capture_output=True)
    port = _free_port()
    subprocess.run([pg_ctl, "-D", str(data), "-o", f"-p {port} -k \"\" -c listen_addresses=127.0.0.1",
                    "-l", str(data / "log"), "-w", "start"], check=True, capture_output=True)
    try:
        yield f"postgresql://postgres@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run([pg_ctl, "-D", str(data), "-m", "immediate", "stop"], capture_output=True)


@pytest.fixture()
def client(dsn, monkeypatch):
    monkeypatch.setenv("PG_DSN", dsn)
    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setenv("PROVISION_TOKEN", PROV)
    monkeypatch.setenv("DEVICE_TOKEN_TTL", "3600")
    monkeypatch.delenv("API_TOKEN", raising=False)
    from fastapi.testclient import TestClient
    from historian import provision
    from historian.api import app
    provision._ready = False
    with psycopg.connect(dsn) as c:
        c.execute("DROP TABLE IF EXISTS device_keys")
        c.execute("DROP TABLE IF EXISTS hub_children")
        c.execute("DROP TABLE IF EXISTS site_transfers")
        c.execute("DROP TABLE IF EXISTS site_owners")
    return TestClient(app)


AUTH = {"Authorization": f"Bearer {PROV}"}


def issue(client, site="forge-a1", device="batmon-01", **kw):
    return client.post("/keys", json={"site": site, "device": device, **kw}, headers=AUTH)


def test_issue_exchange_and_the_token_is_a_device_scoped_broker_jwt(client):
    r = issue(client, label="Battery monitor", issued_by="forge:proj_1")
    assert r.status_code == 201, r.text
    key = r.json()["key"]
    assert key.startswith("msk_") and len(key) >= 36

    t = client.post("/token", json={"key": key})
    assert t.status_code == 200, t.text
    body = t.json()
    assert (body["site"], body["device"], body["expires_in"]) == ("forge-a1", "batmon-01", 3600)
    claims = jwt.decode(body["token"], SECRET, algorithms=["HS256"])
    assert claims["acl"] == {"pub": ["ms/forge-a1/batmon-01/#"],
                             "sub": ["ms/forge-a1/batmon-01/+/+/cmd"]}
    assert 3590 <= claims["exp"] - int(time.time()) <= 3600
    assert claims["username"] == body["username"] == "forge-a1.batmon-01"


def test_the_acl_matches_mint_token_device_role(client):
    sys.path.insert(0, str(ROOT))
    from historian.provision import device_acl
    from tools.mint_token import acl_for
    assert device_acl("s", "d") == acl_for("device", "s", "d")


def test_the_key_is_stored_only_as_a_hash(client, dsn):
    key = issue(client).json()["key"]
    with psycopg.connect(dsn) as c:
        rows = c.execute("SELECT * FROM device_keys").fetchall()
    assert rows and not any(key in str(v) for row in rows for v in row)


def test_a_second_key_for_a_live_device_needs_replace_and_cuts_off_the_old_one(client):
    old = issue(client).json()["key"]
    assert issue(client).status_code == 409
    new = issue(client, replace=True)
    assert new.status_code == 201
    assert client.post("/token", json={"key": old}).status_code == 401
    assert client.post("/token", json={"key": new.json()["key"]}).status_code == 200


def test_revoke_stops_new_tokens_and_reports_the_ttl(client):
    key = issue(client).json()["key"]
    r = client.delete("/keys/forge-a1/batmon-01", headers=AUTH)
    assert r.status_code == 200 and r.json()["connected_until_at_most_s"] == 3600
    assert client.post("/token", json={"key": key}).status_code == 401
    assert client.delete("/keys/forge-a1/batmon-01", headers=AUTH).status_code == 404
    listed = client.get("/keys/forge-a1", headers=AUTH).json()
    assert len(listed) == 1 and listed[0]["revoked_at"] is not None
    assert "key" not in listed[0] and "key_hash" not in listed[0]


def test_provisioning_needs_its_own_token(client, monkeypatch):
    assert client.post("/keys", json={"site": "s", "device": "d"}).status_code == 401
    assert client.post("/keys", json={"site": "s", "device": "d"},
                       headers={"Authorization": "Bearer wrong"}).status_code == 401
    # the read API's static token is not a provisioning token
    monkeypatch.setenv("API_TOKEN", "read-token")
    assert client.post("/keys", json={"site": "s", "device": "d"},
                       headers={"Authorization": "Bearer read-token"}).status_code == 401
    monkeypatch.delenv("PROVISION_TOKEN")
    assert issue(client).status_code == 503


def test_ids_must_be_topic_safe(client):
    for site, device in [("a/b", "d"), ("s", "d+"), ("s", "#"), ("S", "d"), ("keys", "d"),
                         ("s", ""), ("s", "x" * 64), ("$sys", "d")]:
        assert issue(client, site=site, device=device).status_code == 422, (site, device)


def test_garbage_keys_are_refused(client):
    for k in ["", "abc", "msk_", "msk_nope", "Bearer msk_x"]:
        assert client.post("/token", json={"key": k}).status_code == 401


# --- hubs ------------------------------------------------------------------------------------

def hub_token(client, site="forge-a1", hub="hub-01"):
    key = issue(client, site=site, device=hub, role="hub").json()["key"]
    t = client.post("/token", json={"key": key}).json()
    return key, t


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_a_hub_key_mints_a_hub_token_covering_only_itself_until_it_has_children(client):
    _, t = hub_token(client)
    assert (t["role"], t["children"]) == ("hub", [])
    claims = jwt.decode(t["token"], SECRET, algorithms=["HS256"])
    assert claims["acl"] == {"pub": ["ms/forge-a1/hub-01/#"], "sub": ["ms/forge-a1/hub-01/+/+/cmd"]}
    assert (claims["role"], claims["site"], claims["device"]) == ("hub", "forge-a1", "hub-01")
    # a device token carries no role, so it can never pass as a hub
    dkey = issue(client, device="plug-01").json()["key"]
    dtok = client.post("/token", json={"key": dkey}).json()
    assert dtok["role"] == "device" and "role" not in jwt.decode(dtok["token"], SECRET, algorithms=["HS256"])
    assert client.post("/hub/children", json={"radio": "zigbee", "address": "0x00124b0029f3f9a1"},
                       headers=bearer(dtok["token"])).status_code == 403


def test_registering_a_child_returns_a_token_that_covers_it(client):
    key, t = hub_token(client)
    r = client.post("/hub/children", headers=bearer(t["token"]),
                    json={"radio": "zigbee", "address": "0x00124B0029F3F9A1",
                          "model": "TS011F", "name": "pump"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["child"] == "zb-f3f9a1" and body["children"] == ["zb-f3f9a1"]
    acl = jwt.decode(body["token"], SECRET, algorithms=["HS256"])["acl"]
    assert acl["pub"] == ["ms/forge-a1/hub-01/#", "ms/forge-a1/zb-f3f9a1/#"]
    assert acl["sub"] == ["ms/forge-a1/hub-01/+/+/cmd", "ms/forge-a1/zb-f3f9a1/+/+/cmd"]
    # the hub's next token from its key carries the child too
    again = client.post("/token", json={"key": key}).json()
    assert again["children"] == ["zb-f3f9a1"]
    # registering again updates in place
    r2 = client.post("/hub/children", headers=bearer(t["token"]),
                     json={"radio": "zigbee", "address": "0x00124b0029f3f9a1"})
    assert r2.status_code == 201 and r2.json()["children"] == ["zb-f3f9a1"]
    listed = client.get("/hub/children", headers=bearer(t["token"])).json()
    assert [(c["child"], c["model"], c["name"]) for c in listed] == [("zb-f3f9a1", "TS011F", "pump")]
    assert client.get("/hubs/forge-a1/hub-01/children", headers=AUTH).json()[0]["child"] == "zb-f3f9a1"


def test_child_ids_come_from_the_radio_address_or_are_given(client):
    _, t = hub_token(client)
    h = bearer(t["token"])
    for radio, address, want in [("thread", "0A:77:E2:11:22:0a:77:e2", "th-0a77e2"),
                                 ("lora", "70B3D57ED000B41F", "lora-00b41f")]:
        assert client.post("/hub/children", headers=h,
                           json={"radio": radio, "address": address}).json()["child"] == want
    assert client.post("/hub/children", headers=h,
                       json={"radio": "ha", "child": "kitchen-temp",
                             "address": "sensor.kitchen_temperature"}).json()["child"] == "kitchen-temp"
    for bad in [{"radio": "wifi", "address": "aabbccddeeff"}, {"radio": "zigbee", "address": "12"},
                {"radio": "zigbee"}, {"radio": "zigbee", "child": "a/b"},
                {"radio": "zigbee", "child": "hub-01"}]:
        assert client.post("/hub/children", headers=h, json=bad).status_code == 422, bad


def test_a_child_id_is_unique_in_its_site(client):
    _, a = hub_token(client, hub="hub-a")
    _, b = hub_token(client, hub="hub-b")
    issue(client, device="plug-01")
    child = {"radio": "zigbee", "address": "00124b0029f3f9a1"}
    assert client.post("/hub/children", headers=bearer(a["token"]), json=child).status_code == 201
    # another hub cannot take it over
    r = client.post("/hub/children", headers=bearer(b["token"]), json=child)
    assert r.status_code == 409 and "hub-a" in r.json()["detail"]
    # nor can it shadow a device that has its own key
    assert client.post("/hub/children", headers=bearer(b["token"]),
                       json={"radio": "zigbee", "child": "plug-01"}).status_code == 409
    # and a key cannot be issued for an id a hub holds
    assert issue(client, device="zb-f3f9a1").status_code == 409
    # the same id in another site is someone else's device
    _, other = hub_token(client, site="forge-b2", hub="hub-a")
    assert client.post("/hub/children", headers=bearer(other["token"]), json=child).status_code == 201


def test_removing_a_child_takes_it_out_of_the_next_token(client):
    key, t = hub_token(client)
    h = bearer(t["token"])
    for addr in ["aa0001", "aa0002"]:
        client.post("/hub/children", headers=h, json={"radio": "zigbee", "address": addr})
    r = client.delete("/hub/children/zb-aa0001", headers=h)
    assert r.status_code == 200 and r.json()["children"] == ["zb-aa0002"]
    assert r.json()["covered_until_at_most_s"] == 3600
    assert client.delete("/hub/children/zb-aa0001", headers=h).status_code == 404
    # the owner removes one through the provisioning token
    assert client.delete("/hubs/forge-a1/hub-01/children/zb-aa0002",
                         headers=AUTH).status_code == 200
    assert client.post("/token", json={"key": key}).json()["children"] == []
    # once removed, the id is free for a key of its own
    assert issue(client, device="zb-aa0001").status_code == 201


def test_a_revoked_hub_cannot_change_children_and_a_replaced_key_keeps_them(client):
    _, t = hub_token(client)
    client.post("/hub/children", headers=bearer(t["token"]),
                json={"radio": "zigbee", "address": "aa0001"})
    assert client.delete("/keys/forge-a1/hub-01", headers=AUTH).status_code == 200
    # the old token is still unexpired, but the key behind it is gone
    assert client.post("/hub/children", headers=bearer(t["token"]),
                       json={"radio": "zigbee", "address": "aa0002"}).status_code == 401
    assert client.get("/hub/children", headers=bearer(t["token"])).status_code == 401
    new_key = issue(client, device="hub-01", role="hub").json()["key"]
    assert client.post("/token", json={"key": new_key}).json()["children"] == ["zb-aa0001"]


def test_hub_routes_need_a_hub_token_and_the_owner_routes_the_provisioning_token(client):
    child = {"radio": "zigbee", "address": "aa0001"}
    assert client.post("/hub/children", json=child).status_code == 401
    assert client.post("/hub/children", json=child, headers=bearer("junk")).status_code == 401
    forged = jwt.encode({"role": "hub", "site": "forge-a1", "device": "hub-01",
                         "exp": int(time.time()) + 60}, "wrong-secret-0123456789abcdef0123", algorithm="HS256")
    assert client.post("/hub/children", json=child, headers=bearer(forged)).status_code == 401
    _, t = hub_token(client)
    assert client.get("/hubs/forge-a1/hub-01/children", headers=bearer(t["token"])).status_code == 401
    assert issue(client, device="x", role="admin").status_code == 422


def test_a_hub_has_a_child_limit(client, monkeypatch):
    monkeypatch.setenv("HUB_MAX_CHILDREN", "2")
    _, t = hub_token(client)
    h = bearer(t["token"])
    for addr in ["aa0001", "aa0002"]:
        assert client.post("/hub/children", headers=h,
                           json={"radio": "zigbee", "address": addr}).status_code == 201
    r = client.post("/hub/children", headers=h, json={"radio": "zigbee", "address": "aa0003"})
    assert r.status_code == 409 and "second hub" in r.json()["detail"]
    # re-registering an existing child is not a new one
    assert client.post("/hub/children", headers=h,
                       json={"radio": "zigbee", "address": "aa0002"}).status_code == 201


def test_the_hub_acl_matches_mint_token_hub_role(client):
    sys.path.insert(0, str(ROOT))
    from historian.provision import hub_acl
    from tools.mint_token import acl_for
    assert hub_acl("s", "h", ["zb-1", "th-2"]) == acl_for("hub", "s", "h", ["zb-1", "th-2"])


def test_a_live_table_from_before_hubs_upgrades_in_place(client, dsn):
    # the shape deployed on 16 Dec: no role column, no hub_children
    import hashlib
    with psycopg.connect(dsn) as c:
        c.execute("CREATE TABLE device_keys (key_hash text PRIMARY KEY, site text NOT NULL, "
                  "device text NOT NULL, label text, issued_by text, "
                  "created_at timestamptz NOT NULL DEFAULT now(), revoked_at timestamptz, "
                  "last_used_at timestamptz)")
        c.execute("INSERT INTO device_keys (key_hash, site, device) VALUES (%s, 'forge-a1', 'old-01')",
                  (hashlib.sha256(b"msk_existing-key-from-before").hexdigest(),))
    t = client.post("/token", json={"key": "msk_existing-key-from-before"})
    assert t.status_code == 200 and t.json()["role"] == "device"
    _, hub = hub_token(client)
    assert hub["role"] == "hub"
