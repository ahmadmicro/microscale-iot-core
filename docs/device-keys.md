# Device keys

*For whoever provisions devices on the hosted service, by hand or from Forge's server.*

Broker credentials are JWTs signed with one secret, so a long-lived token handed to a device
cannot be withdrawn without rotating that secret for every client. Device keys fix that for
devices without touching the broker:

```
device ──POST /api/token {key}──► API ── key hash live? ──► device-role JWT (24 h)
device ──wss://<domain>/mqtt, password = that JWT──► EMQX (unchanged)
```

- A **device key** (`msk_` + 32 url-safe characters) is long-lived and stored by the device.
  The server keeps only its SHA-256 (`device_keys` table, created by the API on first use).
- The key is traded for a **device-role JWT** with exactly the scope
  `tools/mint_token.py device` gives: publish `ms/<site>/<device>/#`, subscribe
  `ms/<site>/<device>/+/+/cmd`. The response also tells the device its site and id.
- **Revoking** a key stops new tokens at once. A device that is already connected keeps its
  session until its current token expires: EMQX's JWT authenticator runs with
  `disconnect_after_expire = true`. So `DEVICE_TOKEN_TTL` (default 86400 s) is the longest a
  revoked device stays on.

## Provisioning API

All three need `Authorization: Bearer $PROVISION_TOKEN`. That token is separate from
`API_TOKEN` on purpose: minting is not reading. Blank = provisioning disabled (503).

| Call | Does |
|---|---|
| `POST /api/keys` `{site, device, label?, issued_by?, replace?}` | Issues a key; returns it **once**. 409 if the device already has a live key, unless `replace: true` (revokes the old one). |
| `GET /api/keys/<site>` | Lists the site's keys: device, label, issued_by, created, revoked, last used. Never the key. |
| `DELETE /api/keys/<site>/<device>` | Revokes the live key. 404 if there is none. |

Site and device ids are topic levels: 1–63 characters of `a-z 0-9 - _`, starting with a
letter or digit. `keys`, `token`, `health` and `authz` are reserved as site ids.

```bash
curl -s https://iot.microscale.net/api/keys -H "Authorization: Bearer $PROVISION_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"site":"forge-a1b2c3","device":"battery-monitor","label":"Battery monitor","issued_by":"ops"}'
```

## Device side

`POST /api/token {"key": "msk_…"}` → `{token, username, site, device, expires_in}`; `401` for
an unknown or revoked key. The Arduino library
([firmware/arduino/MicroscaleIoT](../firmware/arduino/MicroscaleIoT/README.md)) does this
itself and renews before expiry. Hand-minted device tokens (`mint_token.py device`) still work
as before; they just cannot be revoked one at a time.
