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

Hub keys (`role: "hub"` on POST /keys) are for boxes that publish for devices that hold no key
of their own — Zigbee, Thread and LoRa devices, or Home Assistant entities (docs/radios.md §2).
The hub registers each child, and its token then covers its own topics and every child's:

    POST   /hub/children                (hub's broker JWT) register a child -> fresh token
    GET    /hub/children                (hub's broker JWT) the hub's own children
    DELETE /hub/children/{child}        (hub's broker JWT) drop a child (left the network)
    GET    /hubs/{site}/{hub}/children  (PROVISION_TOKEN) the owner's view
    DELETE /hubs/{site}/{hub}/children/{child}  (PROVISION_TOKEN) the owner removes one
    PUT    /hub/lan                     (hub's broker JWT) the hub's name, addresses and LAN code
    GET    /hubs/{site}/lan             (PROVISION_TOKEN) each hub's LAN dashboard, for Forge
    POST   /hubs/stock/{serial}/reissue (PROVISION_TOKEN) a re-flashed card: a new factory secret

Partner sites (all PROVISION_TOKEN; Forge checks who may act on which site):

    POST   /sites                    a partner's new site pt-xxxxxxxx
    GET    /sites?owner=|partner=    sites an account owns / services
    GET    /sites/{site}
    POST   /sites/{site}/transfer    a handover code, shown once, 14 days
    DELETE /sites/{site}/transfer    cancel an unused one
    POST   /sites/transfer/accept    {code, owner}: the site is the new owner's
    DELETE /sites/{site}/partner     the owner removes the installer's access
    DELETE /sites/{site}             the partner deletes a site never handed over

The broker reads each client's ACL from its JWT and nothing else, so a child is covered from
the hub's next token: registering or removing a child returns one, and the hub reconnects with
it. A child id is unique in its site: never another device's key, never another hub's child.
Revoking the hub's key ends its children's access with it (within DEVICE_TOKEN_TTL); the
children stay registered, so replacing a hub's key does not mean pairing every device again.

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

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel

router = APIRouter()

# topic-safe ids: they become MQTT topic levels, so no '/', '+', '#', '$', spaces
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
# first path segments the API already uses; a site with one of these names would be shadowed
RESERVED_SITES = {"keys", "token", "health", "authz", "hub", "hubs", "sites"}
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
-- 'device' publishes its own subtree; 'hub' also publishes for its registered children
ALTER TABLE device_keys ADD COLUMN IF NOT EXISTS role text NOT NULL DEFAULT 'device';
CREATE TABLE IF NOT EXISTS hub_children (
    site       text NOT NULL,
    child      text NOT NULL,               -- device id in the site's topics
    hub        text NOT NULL,               -- the hub key's device id
    radio      text NOT NULL,               -- zigbee | thread | lora | ble | ha | matter | lorawan
    address    text,                        -- IEEE / EUI-64 / DevEUI / HA entity id
    model      text,
    name       text,                        -- spoken name, set at pairing
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (site, child)
);
CREATE INDEX IF NOT EXISTS hub_children_hub ON hub_children (site, hub);
-- hubs we have made, before and after a customer claims one (docs/hub.md "Claiming a hub")
CREATE TABLE IF NOT EXISTS hub_stock (
    serial       text PRIMARY KEY,          -- the hub's device id once claimed
    secret_hash  text NOT NULL,             -- sha256 of the factory secret on the hub's card
    code_hash    text NOT NULL UNIQUE,      -- sha256 of the claim code on its label
    note         text,                      -- variant, batch
    made_at      timestamptz NOT NULL DEFAULT now(),
    site         text,                      -- set when claimed
    claimed_at   timestamptz,
    claimed_by   text,
    key_sent_at  timestamptz                -- the hub last collected a key
);
-- where each hub's LAN dashboard is, as the hub last said (docs/hub.md "The LAN dashboard")
CREATE TABLE IF NOT EXISTS hub_lan (
    site       text NOT NULL,
    hub        text NOT NULL,
    host       text,                        -- hub-a2b3c4.local
    addresses  text[] NOT NULL DEFAULT '{}', -- the hub's IPv4 addresses on the site's network
    code       text,                        -- the LAN dashboard's code (only works on that network)
    seen_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (site, hub)
);
-- sites a partner sets up for a customer and hands over (docs/hub.md "Partners")
CREATE TABLE IF NOT EXISTS site_owners (
    site           text PRIMARY KEY,        -- pt-xxxxxxxx, made here
    owner          text NOT NULL,           -- forge:<account>; the partner until handover
    partner        text,                    -- the installer; NULL once the owner removes them
    label          text,
    created_at     timestamptz NOT NULL DEFAULT now(),
    handed_over_at timestamptz
);
CREATE INDEX IF NOT EXISTS site_owners_owner ON site_owners (owner);
CREATE INDEX IF NOT EXISTS site_owners_partner ON site_owners (partner);
CREATE TABLE IF NOT EXISTS site_transfers (
    code_hash  text PRIMARY KEY,            -- sha256 of the handover code; the code is shown once
    site       text NOT NULL REFERENCES site_owners(site),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    used_at    timestamptz,
    used_by    text
);
"""

ROLES = ("device", "hub")
# radio -> the prefix of a child id made from its radio address (docs/radios.md §2)
RADIOS = {"zigbee": "zb", "thread": "th", "lora": "lora", "ble": "ble", "ha": "ha", "matter": "mt", "lorawan": "lw"}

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


def hub_acl(site: str, hub: str, children: list[str]) -> dict:
    # the hub's own subtree, then each child's, exactly as a device holding its own key would
    # get it; tools/mint_token.py's hub role must agree (tests/test_device_keys.py)
    ids = [hub, *children]
    return {"pub": [f"ms/{site}/{d}/#" for d in ids],
            "sub": [f"ms/{site}/{d}/+/+/cmd" for d in ids]}


def _max_children() -> int:
    # every child adds two topic filters to the hub's JWT, which travels as the MQTT password
    return int(os.environ.get("HUB_MAX_CHILDREN", "200"))


def mint_device_token(site: str, device: str, secret: str, ttl: int,
                      role: str = "device", children: list[str] | None = None) -> str:
    import jwt as pyjwt
    now = int(time.time())
    acl = hub_acl(site, device, children or []) if role == "hub" else device_acl(site, device)
    claims = {"username": f"{site}.{device}", "acl": acl, "iat": now, "exp": now + ttl}
    if role == "hub":
        # what /hub/children checks; device tokens carry no role, as before
        claims.update(role="hub", site=site, device=device)
    return pyjwt.encode(claims, secret, algorithm="HS256")


def _children(cur, site: str, hub: str) -> list[str]:
    cur.execute("SELECT child FROM hub_children WHERE site=%s AND hub=%s ORDER BY child",
                (site, hub))
    return [r["child"] for r in cur.fetchall()]


def _token_reply(cur, site: str, device: str, role: str) -> dict:
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        raise HTTPException(status_code=503, detail="token service is not configured")
    ttl = _ttl()
    out = {"site": site, "device": device, "role": role, "username": f"{site}.{device}",
           "expires_in": ttl}
    children = None
    if role == "hub":
        children = out["children"] = _children(cur, site, device)
    out["token"] = mint_device_token(site, device, secret, ttl, role, children)
    return out


class IssueRequest(BaseModel):
    site: str
    device: str
    label: str | None = None
    issued_by: str | None = None
    role: str = "device"
    # an existing live key for the same device is an error unless the caller says to
    # replace it — reissuing silently would cut off a working device
    replace: bool = False


@router.post("/keys", status_code=201)
def issue_key(body: IssueRequest, authorization: str | None = Header(None)):
    _require_provisioner(authorization)
    site, device = _check_id("site", body.site), _check_id("device", body.device)
    if body.role not in ROLES:
        raise HTTPException(status_code=422, detail=f"role must be one of {', '.join(ROLES)}")
    ensure_schema()
    key = KEY_PREFIX + secrets.token_urlsafe(24)
    with _conn() as c, c.cursor() as cur:
        cur.execute("SELECT hub FROM hub_children WHERE site=%s AND child=%s", (site, device))
        held = cur.fetchone()
        if held:
            # two credentials for one topic subtree would let either speak for the other
            raise HTTPException(status_code=409,
                                detail=f"{site}/{device} is a child of hub {held['hub']}; "
                                       f"remove it from the hub first")
        cur.execute("SELECT 1 FROM device_keys WHERE site=%s AND device=%s AND revoked_at IS NULL",
                    (site, device))
        if cur.fetchone():
            if not body.replace:
                raise HTTPException(status_code=409,
                                    detail=f"{site}/{device} already has a live key; "
                                           f"pass replace=true to revoke it and issue a new one")
            cur.execute("UPDATE device_keys SET revoked_at=now() "
                        "WHERE site=%s AND device=%s AND revoked_at IS NULL", (site, device))
        cur.execute("INSERT INTO device_keys (key_hash, site, device, label, issued_by, role) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (_hash(key), site, device, body.label, body.issued_by, body.role))
    return {"site": site, "device": device, "role": body.role, "key": key,
            "token_url": "/api/token", "broker": "/mqtt"}


@router.get("/keys/{site}")
def list_keys(site: str, authorization: str | None = Header(None)):
    _require_provisioner(authorization)
    _check_id("site", site)
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        cur.execute("SELECT device, role, label, issued_by, created_at, revoked_at, last_used_at "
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
    key — the device should then stop asking every few seconds (the library backs off).
    A hub's token also covers its registered children, listed in the reply."""
    if not os.environ.get("JWT_SECRET"):
        raise HTTPException(status_code=503, detail="token service is not configured")
    key = (body.key or "").strip()
    if not key.startswith(KEY_PREFIX):
        raise HTTPException(status_code=401, detail="not a device key")
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        cur.execute("UPDATE device_keys SET last_used_at=now() "
                    "WHERE key_hash=%s AND revoked_at IS NULL RETURNING site, device, role",
                    (_hash(key),))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="unknown or revoked device key")
        return _token_reply(cur, row["site"], row["device"], row["role"])


# --- hubs ------------------------------------------------------------------------------------

def _require_hub(authorization: str | None) -> tuple[str, str]:
    """The hub's own broker JWT, and its key still live — a revoked hub's unexpired token
    can no longer change its children."""
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        raise HTTPException(status_code=503, detail="token service is not configured")
    supplied = authorization[7:] if authorization and authorization.startswith("Bearer ") else ""
    try:
        import jwt as pyjwt
        claims = pyjwt.decode(supplied, secret, algorithms=["HS256"])
    except Exception:
        raise HTTPException(status_code=401, detail="bad token")
    if claims.get("role") != "hub":
        raise HTTPException(status_code=403, detail="not a hub token")
    site, hub = claims.get("site"), claims.get("device")
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        cur.execute("SELECT 1 FROM device_keys WHERE site=%s AND device=%s AND role='hub' "
                    "AND revoked_at IS NULL", (site, hub))
        if not cur.fetchone():
            raise HTTPException(status_code=401, detail="this hub's key has been revoked")
    return site, hub


class ChildRequest(BaseModel):
    radio: str
    address: str | None = None     # IEEE / EUI-64 / DevEUI / HA entity id
    child: str | None = None       # default: <radio prefix>-<last 6 hex of the address>
    model: str | None = None
    name: str | None = None


def child_id(radio: str, address: str | None) -> str:
    hexits = re.sub(r"[^0-9a-f]", "", (address or "").lower().removeprefix("0x"))
    if len(hexits) < 6:
        raise HTTPException(status_code=422,
                            detail="give a child id, or a radio address with at least 6 hex digits")
    return f"{RADIOS[radio]}-{hexits[-6:]}"


@router.post("/hub/children", status_code=201)
def add_child(body: ChildRequest, authorization: str | None = Header(None)):
    site, hub = _require_hub(authorization)
    if body.radio not in RADIOS:
        raise HTTPException(status_code=422, detail=f"radio must be one of {', '.join(RADIOS)}")
    child = _check_id("device", body.child) if body.child else child_id(body.radio, body.address)
    if child == hub:
        raise HTTPException(status_code=422, detail="a hub cannot be its own child")
    with _conn() as c, c.cursor() as cur:
        # serialise registrations for this site so the uniqueness checks cannot race
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"hub_children:{site}",))
        cur.execute("SELECT 1 FROM device_keys WHERE site=%s AND device=%s AND revoked_at IS NULL",
                    (site, child))
        if cur.fetchone():
            raise HTTPException(status_code=409,
                                detail=f"{site}/{child} has a key of its own; pick another id")
        cur.execute("SELECT hub FROM hub_children WHERE site=%s AND child=%s", (site, child))
        row = cur.fetchone()
        if row and row["hub"] != hub:
            raise HTTPException(status_code=409,
                                detail=f"{site}/{child} is a child of hub {row['hub']}")
        if not row and len(_children(cur, site, hub)) >= _max_children():
            raise HTTPException(status_code=409,
                                detail=f"hub {hub} has {_max_children()} children, the most "
                                       f"one token can carry; add a second hub")
        # registering again (a re-pair, a hub restart) updates the details, never duplicates
        cur.execute("INSERT INTO hub_children (site, child, hub, radio, address, model, name) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (site, child) DO UPDATE "
                    "SET radio=EXCLUDED.radio, address=EXCLUDED.address, "
                    "model=COALESCE(EXCLUDED.model, hub_children.model), "
                    "name=COALESCE(EXCLUDED.name, hub_children.name)",
                    (site, child, hub, body.radio, body.address, body.model, body.name))
        return {"child": child, **_token_reply(cur, site, hub, "hub")}


def _list(site: str, hub: str) -> list[dict]:
    with _conn() as c, c.cursor() as cur:
        cur.execute("SELECT child, radio, address, model, name, created_at FROM hub_children "
                    "WHERE site=%s AND hub=%s ORDER BY child", (site, hub))
        return cur.fetchall()


def _remove(site: str, hub: str, child: str, reply_token: bool) -> dict:
    with _conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM hub_children WHERE site=%s AND hub=%s AND child=%s",
                    (site, hub, child))
        if not cur.rowcount:
            raise HTTPException(status_code=404, detail=f"{child} is not a child of {hub}")
        out = {"site": site, "hub": hub, "child": child, "removed": True,
               # until the hub reconnects with a fresh token, the old one still covers it
               "covered_until_at_most_s": _ttl()}
        if reply_token:
            out.update(_token_reply(cur, site, hub, "hub"))
        return out


@router.get("/hub/children")
def hub_list_children(authorization: str | None = Header(None)):
    return _list(*_require_hub(authorization))


@router.delete("/hub/children/{child}")
def hub_remove_child(child: str, authorization: str | None = Header(None)):
    site, hub = _require_hub(authorization)
    return _remove(site, hub, _check_id("device", child), reply_token=True)


@router.get("/hubs/{site}/{hub}/children")
def owner_list_children(site: str, hub: str, authorization: str | None = Header(None)):
    _require_provisioner(authorization)
    _check_id("site", site), _check_id("device", hub)
    ensure_schema()
    return _list(site, hub)


@router.delete("/hubs/{site}/{hub}/children/{child}")
def owner_remove_child(site: str, hub: str, child: str,
                       authorization: str | None = Header(None)):
    _require_provisioner(authorization)
    _check_id("site", site), _check_id("device", hub), _check_id("device", child)
    ensure_schema()
    return _remove(site, hub, child, reply_token=False)


# --- claiming a hub --------------------------------------------------------------------------
# A hub leaves us with a serial, a factory secret on its card and a claim code on its label;
# the database keeps hashes of the secret and the code. The customer (through Forge) or a
# partner claims it into a site with the code. The hub, which has no key yet, asks with its
# secret until it is claimed, then gets a hub key once. Nobody types a key in.

CODE_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"     # read off a label: no 0/o, 1/l/i


def _code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(12))
    return "-".join(raw[i:i + 4] for i in range(0, 12, 4))


def normalise_code(code: str) -> str:
    return re.sub(r"[^0-9a-z]", "", (code or "").lower())


class StockRequest(BaseModel):
    serial: str | None = None
    note: str | None = None


@router.post("/hubs/stock", status_code=201)
def stock_hub(body: StockRequest, authorization: str | None = Header(None)):
    """A new hub off the bench: its serial, its factory secret (for its card) and its claim code
    (for its label). Both are shown here once and never again."""
    _require_provisioner(authorization)
    ensure_schema()
    serial = _check_id("device", body.serial) if body.serial else \
        "hub-" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
    secret, code = "msf_" + secrets.token_urlsafe(32), _code()
    with _conn() as c, c.cursor() as cur:
        cur.execute("INSERT INTO hub_stock (serial, secret_hash, code_hash, note) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (serial) DO NOTHING", (serial, _hash(secret), _hash(normalise_code(code)), body.note))
        if not cur.rowcount:
            raise HTTPException(status_code=409, detail=f"hub {serial} is already in stock")
    return {"serial": serial, "secret": secret, "code": code}


def _stock_row(cur, serial: str) -> dict:
    cur.execute("SELECT serial, note, made_at, site, claimed_at, claimed_by, key_sent_at "
                "FROM hub_stock WHERE serial=%s", (serial,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"no hub {serial}")
    return row


@router.get("/hubs/stock")
def stock_for_site(site: str, authorization: str | None = Header(None)):
    """The hubs claimed into a site, collected their key or not (a hub claimed a moment ago,
    still in its box, is on the list too)."""
    _require_provisioner(authorization)
    site = _check_id("site", site)
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        cur.execute("SELECT serial, note, made_at, site, claimed_at, claimed_by, key_sent_at "
                    "FROM hub_stock WHERE site=%s ORDER BY claimed_at, serial", (site,))
        return cur.fetchall()


@router.get("/hubs/stock/{serial}")
def stock_status(serial: str, authorization: str | None = Header(None)):
    _require_provisioner(authorization)
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        return _stock_row(cur, _check_id("device", serial))


class ClaimRequest(BaseModel):
    code: str
    site: str
    claimed_by: str | None = None      # who claimed it: "forge:<account>", a partner id


@router.post("/hubs/claim")
def claim_hub(body: ClaimRequest, authorization: str | None = Header(None)):
    """Put a hub into a site by the code on its label. Claiming it again into the same site is
    fine (a retry); into another site is refused until it is released."""
    _require_provisioner(authorization)
    site = _check_id("site", body.site)
    code = normalise_code(body.code)
    if len(code) != 12:
        raise HTTPException(status_code=422, detail="a claim code is 12 letters and digits (xxxx-xxxx-xxxx)")
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        cur.execute("SELECT serial, site FROM hub_stock WHERE code_hash=%s FOR UPDATE", (_hash(code),))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="no hub has that code: check the label")
        serial = row["serial"]
        if row["site"] == site:
            return {"site": site, "hub": serial, "already": True}
        if row["site"]:
            raise HTTPException(status_code=409, detail="that hub belongs to another site: its owner "
                                                        "must release it first")
        cur.execute("SELECT 1 FROM device_keys WHERE site=%s AND device=%s AND revoked_at IS NULL "
                    "UNION SELECT 1 FROM hub_children WHERE site=%s AND child=%s", (site, serial, site, serial))
        if cur.fetchone():
            raise HTTPException(status_code=409, detail=f"{site} already has a device {serial}")
        cur.execute("UPDATE hub_stock SET site=%s, claimed_at=now(), claimed_by=%s, key_sent_at=NULL "
                    "WHERE serial=%s", (site, body.claimed_by, serial))
    return {"site": site, "hub": serial, "already": False}


@router.delete("/hubs/stock/{serial}/claim")
def release_hub(serial: str, authorization: str | None = Header(None)):
    """Take a hub out of its site (resale, a swap under warranty): its key is revoked, its
    children are forgotten, and its code can be claimed again."""
    _require_provisioner(authorization)
    serial = _check_id("device", serial)
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        row = _stock_row(cur, serial)
        if not row["site"]:
            raise HTTPException(status_code=404, detail=f"hub {serial} is not claimed")
        cur.execute("UPDATE device_keys SET revoked_at=now() WHERE site=%s AND device=%s AND revoked_at IS NULL",
                    (row["site"], serial))
        cur.execute("DELETE FROM hub_children WHERE site=%s AND hub=%s", (row["site"], serial))
        cur.execute("DELETE FROM hub_lan WHERE site=%s AND hub=%s", (row["site"], serial))
        cur.execute("UPDATE hub_stock SET site=NULL, claimed_at=NULL, claimed_by=NULL, key_sent_at=NULL "
                    "WHERE serial=%s", (serial,))
    return {"hub": serial, "site": row["site"], "released": True, "connected_until_at_most_s": _ttl()}


# --- the LAN dashboard -----------------------------------------------------------------------
# A hub from the SD image sets itself up with nobody watching, so the dashboard link `hubctl
# setup` prints is seen by no one. The hub tells the cloud its name, its addresses and the
# dashboard's code instead, and Forge shows the link to the site's owner and installer. The code
# opens the dashboard only from the site's own network.

LAN_HOST_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}(\.local)?$")
IPV4_RE = re.compile(r"^(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)$")


class LanRequest(BaseModel):
    host: str | None = None
    addresses: list[str] = []
    code: str | None = None


@router.put("/hub/lan")
def hub_report_lan(body: LanRequest, authorization: str | None = Header(None)):
    site, hub = _require_hub(authorization)
    host = (body.host or "").strip().lower() or None
    if host and not LAN_HOST_RE.match(host):
        raise HTTPException(status_code=422, detail="host: a plain hostname or name.local")
    if host and not host.endswith(".local"):
        host += ".local"
    addresses = [a for a in body.addresses if IPV4_RE.match(a or "")][:4]
    code = (body.code or "").strip() or None
    if code and not re.fullmatch(r"[A-Za-z0-9_-]{6,64}", code):
        raise HTTPException(status_code=422, detail="code: letters, digits, - and _ only")
    with _conn() as c, c.cursor() as cur:
        cur.execute("INSERT INTO hub_lan (site, hub, host, addresses, code, seen_at) "
                    "VALUES (%s, %s, %s, %s, %s, now()) ON CONFLICT (site, hub) DO UPDATE "
                    "SET host=EXCLUDED.host, addresses=EXCLUDED.addresses, code=EXCLUDED.code, seen_at=now()",
                    (site, hub, host, addresses, code))
    return {"site": site, "hub": hub, "host": host, "addresses": addresses}


@router.get("/hubs/{site}/lan")
def owner_list_lan(site: str, authorization: str | None = Header(None)):
    _require_provisioner(authorization)
    site = _check_id("site", site)
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        # only hubs that still hold a live key on the site: a released hub's link is gone
        cur.execute("SELECT l.hub, l.host, l.addresses, l.code, l.seen_at FROM hub_lan l "
                    "WHERE l.site=%s AND EXISTS (SELECT 1 FROM device_keys k WHERE k.site=l.site "
                    "AND k.device=l.hub AND k.role='hub' AND k.revoked_at IS NULL) ORDER BY l.hub", (site,))
        return cur.fetchall()


# --- a re-flashed card -----------------------------------------------------------------------
# Re-flashing a hub's card wipes its factory secret and its key. The site's owner or installer
# (through Forge, which checks who they are) gets a new factory secret for the same serial: the
# hub stays on its site with its children and its label's claim code, its old key is revoked,
# and the new card collects a new key on its first start, as a new hub does.

class ReissueRequest(BaseModel):
    site: str


@router.post("/hubs/stock/{serial}/reissue")
def reissue_factory(serial: str, body: ReissueRequest, authorization: str | None = Header(None)):
    _require_provisioner(authorization)
    serial, site = _check_id("device", serial), _check_id("site", body.site)
    ensure_schema()
    secret = "msf_" + secrets.token_urlsafe(32)
    with _conn() as c, c.cursor() as cur:
        cur.execute("SELECT site FROM hub_stock WHERE serial=%s FOR UPDATE", (serial,))
        row = cur.fetchone()
        if not row or row["site"] != site:
            raise HTTPException(status_code=404, detail=f"no hub {serial} on {site}")
        cur.execute("UPDATE hub_stock SET secret_hash=%s, key_sent_at=NULL WHERE serial=%s",
                    (_hash(secret), serial))
        cur.execute("UPDATE device_keys SET revoked_at=now() WHERE site=%s AND device=%s AND revoked_at IS NULL",
                    (site, serial))
        cur.execute("DELETE FROM hub_lan WHERE site=%s AND hub=%s", (site, serial))
    return {"serial": serial, "site": site, "secret": secret, "connected_until_at_most_s": _ttl()}


class CollectRequest(BaseModel):
    serial: str
    secret: str


@router.post("/hub/claim")
def collect_key(body: CollectRequest):
    """The hub's own call while it has no key: 202 until it is claimed, then its hub key, once
    per claim. Asking again is answered only while the key it was given has never been used (the
    reply was lost on the way); after that, revoking the key really cuts the hub off, and a new
    key takes a release and a fresh claim."""
    serial = _check_id("device", body.serial)
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        cur.execute("SELECT secret_hash, site, key_sent_at FROM hub_stock WHERE serial=%s FOR UPDATE", (serial,))
        row = cur.fetchone()
        if not row or not hmac.compare_digest(row["secret_hash"], _hash(body.secret or "")):
            raise HTTPException(status_code=401, detail="unknown hub or wrong factory secret")
        if not row["site"]:
            return Response(status_code=202, content=b'{"claimed": false}', media_type="application/json")
        site = row["site"]
        if row["key_sent_at"] is not None:
            cur.execute("SELECT 1 FROM device_keys WHERE site=%s AND device=%s AND revoked_at IS NULL "
                        "AND last_used_at IS NULL", (site, serial))
            if not cur.fetchone():
                raise HTTPException(status_code=409, detail="this hub has collected its key for this claim; "
                                                            "release it and claim it again for a new one")
        key = KEY_PREFIX + secrets.token_urlsafe(24)
        cur.execute("UPDATE device_keys SET revoked_at=now() WHERE site=%s AND device=%s AND revoked_at IS NULL",
                    (site, serial))
        cur.execute("INSERT INTO device_keys (key_hash, site, device, label, issued_by, role) "
                    "VALUES (%s, %s, %s, %s, %s, 'hub')", (_hash(key), site, serial, "claimed hub", "claim"))
        cur.execute("UPDATE hub_stock SET key_sent_at=now() WHERE serial=%s", (serial,))
    return {"claimed": True, "site": site, "device": serial, "role": "hub", "key": key}


# --- partner sites -------------------------------------------------------------------------
# A partner (an installer) sets a site up before the customer has an account: makes the site,
# claims hubs into it, issues device keys, then hands it over with a code the customer enters in
# Forge. The site keeps its name, so no hub or device needs a new key and the history stays.
# The partner keeps access (to service it) until the owner removes them. Who may act on a site
# is Forge's check: it passes the signed-in account as owner / partner / by.

TRANSFER_DAYS = 14
_SELECT_SITE = "SELECT site, owner, partner, label, created_at, handed_over_at FROM site_owners"


def _who(kind: str, value: str | None) -> str:
    value = (value or "").strip()
    if not value or len(value) > 200:
        raise HTTPException(status_code=422, detail=f"{kind} is required (at most 200 characters)")
    return value


def _site_row(cur, site: str) -> dict:
    cur.execute(_SELECT_SITE + " WHERE site=%s", (site,))
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"no partner site {site}")
    return row


class SiteRequest(BaseModel):
    owner: str
    label: str | None = None


@router.post("/sites", status_code=201)
def create_site(body: SiteRequest, authorization: str | None = Header(None)):
    """A partner's new site. The partner owns it, and is its partner, until the handover."""
    _require_provisioner(authorization)
    owner = _who("owner", body.owner)
    label = (body.label or "").strip()[:120] or None
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        for _ in range(5):
            site = "pt-" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
            cur.execute("INSERT INTO site_owners (site, owner, partner, label) VALUES (%s, %s, %s, %s) "
                        "ON CONFLICT (site) DO NOTHING", (site, owner, owner, label))
            if cur.rowcount:
                return _site_row(cur, site)
    raise HTTPException(status_code=500, detail="could not pick a free site name")


@router.get("/sites")
def list_sites(owner: str | None = None, partner: str | None = None,
               authorization: str | None = Header(None)):
    """Sites an account owns (owner=) or installed and still services (partner=)."""
    _require_provisioner(authorization)
    if not owner and not partner:
        raise HTTPException(status_code=422, detail="give owner= or partner=")
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        if owner:
            cur.execute(_SELECT_SITE + " WHERE owner=%s ORDER BY created_at, site", (owner,))
        else:
            cur.execute(_SELECT_SITE + " WHERE partner=%s ORDER BY created_at, site", (partner,))
        return cur.fetchall()


@router.get("/sites/{site}")
def get_site(site: str, authorization: str | None = Header(None)):
    _require_provisioner(authorization)
    site = _check_id("site", site)
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        return _site_row(cur, site)


class TransferRequest(BaseModel):
    by: str


@router.post("/sites/{site}/transfer", status_code=201)
def make_transfer(site: str, body: TransferRequest, authorization: str | None = Header(None)):
    """A handover code for the site, shown once. A new code replaces any unused earlier one."""
    _require_provisioner(authorization)
    site = _check_id("site", site)
    by = _who("by", body.by)
    ensure_schema()
    code = _code()
    with _conn() as c, c.cursor() as cur:
        _site_row(cur, site)
        cur.execute("DELETE FROM site_transfers WHERE site=%s AND used_at IS NULL", (site,))
        cur.execute("INSERT INTO site_transfers (code_hash, site, created_by, expires_at) "
                    "VALUES (%s, %s, %s, now() + make_interval(days => %s)) RETURNING expires_at",
                    (_hash(normalise_code(code)), site, by, TRANSFER_DAYS))
        expires_at = cur.fetchone()["expires_at"]
    return {"site": site, "code": code, "expires_at": expires_at}


@router.delete("/sites/{site}/transfer")
def cancel_transfer(site: str, authorization: str | None = Header(None)):
    _require_provisioner(authorization)
    site = _check_id("site", site)
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        _site_row(cur, site)
        cur.execute("DELETE FROM site_transfers WHERE site=%s AND used_at IS NULL", (site,))
        return {"site": site, "cancelled": cur.rowcount}


class AcceptRequest(BaseModel):
    code: str
    owner: str


@router.post("/sites/transfer/accept")
def accept_transfer(body: AcceptRequest, authorization: str | None = Header(None)):
    """The new owner enters the code: the site is theirs. The partner keeps access."""
    _require_provisioner(authorization)
    owner = _who("owner", body.owner)
    code = normalise_code(body.code)
    if len(code) != 12:
        raise HTTPException(status_code=422, detail="a handover code is 12 letters and digits (xxxx-xxxx-xxxx)")
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        cur.execute("SELECT site, expires_at < now() AS expired, used_at, used_by FROM site_transfers "
                    "WHERE code_hash=%s FOR UPDATE", (_hash(code),))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="no handover has that code: check it with your installer")
        if row["used_at"] is not None:
            if row["used_by"] == owner:
                return {**_site_row(cur, row["site"]), "already": True}
            raise HTTPException(status_code=409, detail="that handover code has been used")
        if row["expired"]:
            raise HTTPException(status_code=410, detail="that handover code has expired: ask your installer "
                                                        "for a new one")
        cur.execute("UPDATE site_transfers SET used_at=now(), used_by=%s WHERE code_hash=%s",
                    (owner, _hash(code)))
        cur.execute("UPDATE site_owners SET owner=%s, handed_over_at=now() WHERE site=%s", (owner, row["site"]))
        return {**_site_row(cur, row["site"]), "already": False}


@router.delete("/sites/{site}/partner")
def remove_partner(site: str, authorization: str | None = Header(None)):
    """The owner takes the installer's access away. Unused handover codes go with it."""
    _require_provisioner(authorization)
    site = _check_id("site", site)
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        row = _site_row(cur, site)
        if row["partner"] == row["owner"]:
            raise HTTPException(status_code=409, detail="the site has not been handed over: its partner "
                                                        "still owns it")
        cur.execute("UPDATE site_owners SET partner=NULL WHERE site=%s", (site,))
        cur.execute("DELETE FROM site_transfers WHERE site=%s AND used_at IS NULL", (site,))
        return _site_row(cur, site)


@router.delete("/sites/{site}")
def delete_site(site: str, authorization: str | None = Header(None)):
    """A partner's site that was never handed over (a test, a lost job): every key revoked, its
    hubs released so their codes can be claimed again, the site gone. Once a customer owns it,
    it is theirs: 409."""
    _require_provisioner(authorization)
    site = _check_id("site", site)
    ensure_schema()
    with _conn() as c, c.cursor() as cur:
        cur.execute(_SELECT_SITE + " WHERE site=%s FOR UPDATE", (site,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"no partner site {site}")
        if row["handed_over_at"] is not None or row["partner"] != row["owner"]:
            raise HTTPException(status_code=409, detail="the site has been handed over: it belongs to its "
                                                        "owner now")
        cur.execute("UPDATE device_keys SET revoked_at=now() WHERE site=%s AND revoked_at IS NULL", (site,))
        keys = cur.rowcount
        cur.execute("DELETE FROM hub_children WHERE site=%s", (site,))
        cur.execute("DELETE FROM hub_lan WHERE site=%s", (site,))
        cur.execute("UPDATE hub_stock SET site=NULL, claimed_at=NULL, claimed_by=NULL, key_sent_at=NULL "
                    "WHERE site=%s RETURNING serial", (site,))
        hubs = [r["serial"] for r in cur.fetchall()]
        cur.execute("DELETE FROM site_transfers WHERE site=%s", (site,))
        cur.execute("DELETE FROM site_owners WHERE site=%s", (site,))
    return {"site": site, "deleted": True, "keys_revoked": keys, "hubs_released": hubs,
            "connected_until_at_most_s": _ttl()}
