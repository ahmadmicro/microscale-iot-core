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
