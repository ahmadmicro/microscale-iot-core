"""
Device keys — per-device credentials that can be revoked one at a time.

Broker credentials are JWTs signed with one shared secret, so a long-lived token cannot be
withdrawn without rotating that secret for everyone. A device key fixes that without touching
the broker: the device holds a long-lived random KEY (shown once, stored here only as a
SHA-256 hash) and trades it for a short-lived device-role JWT:

    POST /keys                      (PROVISION_TOKEN)  issue a key for <site>/<device>
    GET  /keys/{site}               (PROVISION_TOKEN)  list a site's keys (never the secret)
    DELETE /keys/{site}/{device}    (PROVISION_TOKEN)  revoke that device's key
    POST /token                     (the device key)   -> {token, expires_in, site, device}

Revoking stops new tokens at once. A device already connected keeps its session until its
current token expires (EMQX's JWT authenticator disconnects a client when `exp` passes), so
DEVICE_TOKEN_TTL is the longest a revoked device can stay on the broker. Default 24 h.

PROVISION_TOKEN is a separate secret from API_TOKEN on purpose: the one that can mint
credentials (held by Forge's server) should not also read every site's history, and the
read-everything token should not mint. Unset = provisioning disabled (503), never open.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

router = APIRouter()

# topic-safe ids: they become MQTT topic levels, so no '/', '+', '#', '$', spaces
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
# first path segments the API already uses; a site with one of these names would be shadowed
RESERVED_SITES = {"keys", "token", "health", "authz"}
KEY_PREFIX = "msk_"

DDL = """
CREATE TABLE IF NOT EXISTS device_keys (
    key_hash     text PRIMARY KEY,          -- sha256 hex of the key; the key itself is never stored
    site         text NOT NULL,
    device       text NOT NULL,
    label        text,
    issued_by    text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    revoked_at   timestamptz,
    last_used_at timestamptz
);
-- one live key per device; revoked keys stay for the audit trail
CREATE UNIQUE INDEX IF NOT EXISTS device_keys_live
    ON device_keys (site, device) WHERE revoked_at IS NULL;
"""

_ready = False


def _conn():
    from historian.api import _conn as conn  # one connection recipe for the whole API
    return conn()


def ensure_schema() -> None:
    """Create the table on first use. The historian's schema.sql only runs when the
    database is first initialised, so a live deployment would never get it from there."""
    global _ready
    if _ready:
        return
    with _conn() as c, c.cursor() as cur:
        cur.execute(DDL)
    _ready = True


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _ttl() -> int:
    return int(os.environ.get("DEVICE_TOKEN_TTL", "86400"))


def _require_provisioner(authorization: str | None) -> str:
    expected = os.environ.get("PROVISION_TOKEN")
    if not expected:
        raise HTTPException(status_code=503, detail="provisioning is not enabled on this server")
    supplied = authorization[7:] if authorization and authorization.startswith("Bearer ") else ""
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="bad provisioning token")
    return "provisioner"


def _check_id(kind: str, value: str) -> str:
    if not ID_RE.match(value or ""):
        raise HTTPException(
            status_code=422,
            detail=f"{kind} must be 1-63 characters of a-z, 0-9, '-' or '_', starting with a "
                   f"letter or digit (it becomes an MQTT topic level)")
    if kind == "site" and value in RESERVED_SITES:
        raise HTTPException(status_code=422, detail=f"'{value}' is reserved and cannot be a site id")
    return value


def device_acl(site: str, device: str) -> dict:
    # the device role's scope from tools/mint_token.py (tools/ is not in the API image;
    # tests/test_device_keys.py fails if the two ever differ)
    return {"pub": [f"ms/{site}/{device}/#"], "sub": [f"ms/{site}/{device}/+/+/cmd"]}


def mint_device_token(site: str, device: str, secret: str, ttl: int) -> str:
    import jwt as pyjwt
    now = int(time.time())
    return pyjwt.encode({"username": f"{site}.{device}", "acl": device_acl(site, device),
                         "iat": now, "exp": now + ttl}, secret, algorithm="HS256")


class IssueRequest(BaseModel):
    site: str
    device: str
    label: str | None = None
    issued_by: str | None = None
    # an existing live key for the same device is an error unless the caller says to
    # replace it — reissuing silently would cut off a working device
    replace: bool = False


@router.post("/keys", status_code=201)
def issue_key(body: IssueRequest, authorization: str | None = Header(None)):
    _require_provisioner(authorization)
    site, device = _check_id("site", body.site), _check_id("device", body.device)
    ensure_schema()
    key = KEY_PREFIX + secrets.token_urlsafe(24)
    with _conn() as c, c.cursor() as cur:
        cur.execute("SELECT 1 FROM device_keys WHERE site=%s AND device=%s AND revoked_at IS NULL",
                    (site, device))
        if cur.fetchone():
            if not body.replace:
                raise HTTPException(status_code=409,
                                    detail=f"{site}/{device} already has a live key; "
                                           f"pass replace=true to revoke it and issue a new one")
            cur.execute("UPDATE device_keys SET revoked_at=now() "
                        "WHERE site=%s AND device=%s AND revoked_at IS NULL", (site, device))
        cur.execute("INSERT INTO device_keys (key_hash, site, device, label, issued_by) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (_hash(key), site, device, body.label, body.issued_by))
    return {"site": site, "device": device, "key": key,
            "token_url": "/api/token", "broker": "/mqtt"}


@router.get("/keys/{site}")
def list_keys(site: str, authorization: str | None = Header(None)):
    _require_provisioner(authorization)
    _check_id("site", site)
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        cur.execute("SELECT device, label, issued_by, created_at, revoked_at, last_used_at "
                    "FROM device_keys WHERE site=%s ORDER BY device, created_at", (site,))
        return cur.fetchall()


@router.delete("/keys/{site}/{device}")
def revoke_key(site: str, device: str, authorization: str | None = Header(None)):
    _require_provisioner(authorization)
    _check_id("site", site), _check_id("device", device)
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        cur.execute("UPDATE device_keys SET revoked_at=now() "
                    "WHERE site=%s AND device=%s AND revoked_at IS NULL", (site, device))
        revoked = cur.rowcount
    if not revoked:
        raise HTTPException(status_code=404, detail=f"{site}/{device} has no live key")
    return {"site": site, "device": device, "revoked": True,
            "connected_until_at_most_s": _ttl()}


class TokenRequest(BaseModel):
    key: str


@router.post("/token")
def exchange(body: TokenRequest):
    """The device's call: key in, short-lived broker JWT out. 401 for an unknown or revoked
    key — the device should then stop asking every few seconds (the library backs off)."""
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        raise HTTPException(status_code=503, detail="token service is not configured")
    key = (body.key or "").strip()
    if not key.startswith(KEY_PREFIX):
        raise HTTPException(status_code=401, detail="not a device key")
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        cur.execute("UPDATE device_keys SET last_used_at=now() "
                    "WHERE key_hash=%s AND revoked_at IS NULL RETURNING site, device",
                    (_hash(key),))
        row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="unknown or revoked device key")
    ttl = _ttl()
    return {"token": mint_device_token(row["site"], row["device"], secret, ttl),
            "username": f"{row['site']}.{row['device']}",
            "site": row["site"], "device": row["device"], "expires_in": ttl}
