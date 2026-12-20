"""
A hub's side of the provisioning API (docs/radios.md §2, docs/device-keys.md): one hub key,
traded for a short-lived broker token that covers the hub and every child it has registered.

    hub = HubSession("https://iot.example.com/api", key)
    hub.login()                       # POST /token: site, hub id, username, token, children
    hub.register("zigbee", "0x00124b0029b3f9a1", model="aqara.wsdcgq11lm", name="Office")
    if hub.token_changed():           # a registration or a renewal minted a new token
        client.username_pw_set(hub.username, hub.token); client.reconnect()

Every bridge behind a hub (Zigbee2MQTT now; Thread and LoRa later) uses this, so the rules
live in one place:

  * The broker takes each client's ACL from its JWT and nothing else, so a child registered
    after the hub connected is NOT covered until the hub reconnects with the token the
    registration returned. Register a batch, then reconnect once.
  * Renew well before expiry (at 80 % of the TTL); a renewal keeps the children.
  * A refused child (409: it is another hub's child, or holds a key of its own) is remembered
    and not asked for again on every pass.
  * A 401 on login means the key was revoked: back off (up to 10 minutes), never hammer.

`http` is injectable: tests pass the API's own TestClient, so the real provisioning code runs.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable

# http(method, url, body, headers) -> (status, json)
Http = Callable[[str, str, dict | None, dict], tuple[int, Any]]

RENEW_AT = 0.8          # of the token's lifetime
MAX_BACKOFF_S = 600.0


def urllib_http(method: str, url: str, body: dict | None, headers: dict) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None


class HubError(RuntimeError):
    def __init__(self, status: int, detail: Any):
        super().__init__(f"{status}: {detail}")
        self.status = status
        self.detail = detail


class HubSession:
    def __init__(self, api: str, key: str, *, http: Http | None = None,
                 clock: Callable[[], float] = time.time):
        self.api = api.rstrip("/")
        self.key = key.strip()
        self._http = http or urllib_http
        self._clock = clock
        self.site: str | None = None
        self.hub: str | None = None
        self.username: str | None = None
        self.token: str | None = None
        self.children: set[str] = set()
        self.refused: dict[str, str] = {}       # radio address -> why the API said no
        self._expires_at = 0.0
        self._renew_at = 0.0
        self._changed = False
        self._retry_at = 0.0
        self._backoff = 5.0

    # ---- token ----
    def _take(self, reply: dict) -> None:
        self.site, self.hub = reply["site"], reply["device"]
        self.username, self.token = reply["username"], reply["token"]
        self.children = set(reply.get("children") or [])
        ttl = float(reply.get("expires_in") or 3600)
        now = self._clock()
        self._expires_at = now + ttl
        self._renew_at = now + ttl * RENEW_AT
        self._changed = True

    def login(self) -> None:
        """Key in, token out. Raises HubError (401: revoked or unknown key)."""
        status, body = self._http("POST", f"{self.api}/token", {"key": self.key}, {})
        if status != 200:
            raise HubError(status, (body or {}).get("detail") if isinstance(body, dict) else body)
        if (body or {}).get("role") != "hub":
            raise HubError(403, "this key is not a hub key: issue it with role \"hub\"")
        self._take(body)
        self._backoff = 5.0

    def due(self) -> bool:
        """Time to renew (or to retry a failed login)."""
        now = self._clock()
        return now >= self._retry_at and (self.token is None or now >= self._renew_at)

    def renew(self) -> bool:
        """Log in again if due. False (and a back-off) when the API refused or was unreachable."""
        if not self.due():
            return True
        try:
            self.login()
            return True
        except (HubError, OSError) as e:
            self._retry_at = self._clock() + self._backoff
            self._backoff = min(self._backoff * 2, MAX_BACKOFF_S)
            print(f"hub: token renewal failed ({e}); next try in {self._retry_at - self._clock():.0f} s")
            return False

    def token_changed(self) -> bool:
        """True once after every new token: reconnect with it."""
        changed, self._changed = self._changed, False
        return changed

    # ---- children ----
    def covers(self, child: str) -> bool:
        return child in self.children

    def register(self, radio: str, address: str | None, *, child: str | None = None,
                 model: str | None = None, name: str | None = None) -> str | None:
        """Register a child (idempotent: a re-pair updates its details). Returns its id, or None
        when the API refused it — the reason is kept in `refused` and it is not asked again."""
        if address and address in self.refused:
            return None
        body = {"radio": radio, "address": address, "child": child, "model": model, "name": name}
        status, reply = self._http("POST", f"{self.api}/hub/children",
                                   {k: v for k, v in body.items() if v is not None},
                                   {"Authorization": f"Bearer {self.token}"})
        if status == 201:
            # a new token comes back every time; only reconnect when it covers a new child
            # (renaming one, or a re-pair, leaves the old token just as good)
            before, pending = set(self.children), self._changed
            self._take(reply)
            if self.children == before:
                self._changed = pending
            return reply["child"]
        detail = reply.get("detail") if isinstance(reply, dict) else reply
        if status in (409, 422) and address:
            self.refused[address] = str(detail)
            print(f"hub: {radio} device {address} not registered: {detail}")
            return None
        raise HubError(status, detail)
