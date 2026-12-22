# The Microscale hub

One software bundle (`deploy/hub/`) for every hub variant: a bought Pi-class board in our case,
or our own board. It finds the radios plugged into it and runs only what they need. It keeps the
site working when the internet is down (docs/radios.md §6a).

## What runs on it

| Program | Talks to | Always? |
|---|---|---|
| mosquitto: the hub's own broker | everything on the hub | yes |
| **cloud link** (`hub/cloud_link.py`) | the hub's broker and iot.microscale.net, the only program that does | yes |
| scheduler (`hub/scheduler.py`) | the hub's broker | yes (idle with no schedules) |
| LAN dashboard (nginx on port 80) | the hub's broker, through `/mqtt` | yes |
| Zigbee2MQTT + the Zigbee bridge | the hub's broker + the coordinator stick | a Zigbee stick found |
| OTBR + matter.js Matter server + the Matter bridge | the hub's broker + the ESP32-H2 RCP + Bluetooth | a Thread RCP found |
| the LoRa bridge | the hub's broker + our LoRa Modem on USB | a LoRa modem found |
| SX1302 packet forwarder + ChirpStack Gateway Bridge + ChirpStack (Postgres, Redis, REST API) + the ChirpStack bridge | the hub's broker + the LoRaWAN concentrator | `lorawan:` in hub.yaml (docs/lorawan.md); `chirpstack: cloud` runs the gateway side only |
| HEM kernel | the hub's broker | `hem:` in hub.yaml (`--dry-run` until `live: true`) |

The bridges are the same programs as on an edge box, run unchanged: their `hub.api` points at the
cloud link's copy of the provisioning API (`127.0.0.1:8091`), which answers `POST /token` and
`/hub/children` the way the cloud does. So no bridge holds the hub key, and a device paired with
the internet down is a child at once. Its id comes from the cloud's own rule (`zb-` + the last 6
hex digits of the address, `iotcore.hub.child_id`), and it is registered with the cloud when the
internet returns.

## When the internet goes

- **Switching works.** Commands from the LAN dashboard, HEM and the scheduler go straight to the
  bridges on the hub's broker, and never go to the cloud.
- **Readings are kept.** They go to a spool on disk (sqlite, up to 200,000 readings, oldest
  dropped first, and it survives a power cut). On reconnect they go up oldest first, marked
  `q:stale`, then each value's latest copy. The historian ignores repeats (time + seq).
- **Nothing is applied twice.** The cloud session is a clean one, so a command sent from the
  cloud dashboard while the hub was offline is never delivered late. Its sender sees no ack and
  shows the device unreachable. A command that comes down twice (same `id`) runs once, and one
  past its `exp` is dropped.
- **What stops:** the cloud dashboard shows the hub offline (the link's will). History charts
  and the planner need the internet. The LAN dashboard says history is on iot.microscale.net.
- **First boot needs the internet once,** so the hub can learn its site from its key. After that
  it starts with no internet at all.

## Claiming a hub

A hub leaves the bench with no key. It has a **serial**, a **factory secret** on its card and a
**claim code** on its label.

1. **Stocking it (us):** `python tools/stock_hub.py --boot-dir <card's boot partition>` for a
   card written with the hub image (below), or `--config-dir <card>/deploy/hub/config` for one
   installed by hand. It calls `POST /api/hubs/stock` (provisioning token), writes `factory.json`
   (serial + secret) on the card and prints the label: the serial and the code,
   `xxxx-xxxx-xxxx`. The API keeps only hashes of the secret and the code, so neither can be
   shown again.
2. **Claiming it (the customer, through Forge, or a partner):** `POST /api/hubs/claim
   {code, site, claimed_by}`. The code may be typed in any case, with spaces or dashes.
   Claiming it again into the same site is fine; into another site is refused until the hub is
   released.
3. **The hub collects its key:** with no key, the cloud link asks `POST /api/hub/claim {serial,
   secret}` every 30 s. The answer is 202 until the hub is claimed, then a hub key, which it saves
   in `config/hub.key` (mode 600) before carrying on as usual. Nobody types a key in.
4. **One key per claim.** Asking again only works while the key it was given has never been
   used (the reply was lost on the way). After that, revoking the hub's key really cuts it off.
5. **Releasing it** (sold on, swapped under warranty): `DELETE /api/hubs/stock/<serial>/claim`.
   This revokes its key and forgets its children, and the code can then be claimed again. A
   released hub's key is refused, so it goes back to asking with its secret.

`GET /api/hubs/stock/<serial>` shows a hub's state: where it is claimed, by whom, when it
collected its key. `GET /api/hubs/stock?site=<site>` lists the hubs claimed into a site, including
one still in its box (no key collected yet): Forge's "Your hubs" page reads it.

## Partners: set up, then hand over

An installer (a **partner**) often sets a site up before the customer has an account. The
partner signs in to Forge (an account flagged as a partner) and works from its partner page:

1. **A new site:** `POST /api/sites {owner, label}` makes `pt-xxxxxxxx`, owned by the partner,
   who is also its partner.
2. **Hubs and devices:** the partner claims hubs into it with their label codes and makes device
   keys for it, exactly as a customer does for their own site.
3. **The handover:** `POST /api/sites/<site>/transfer {by}` makes a handover code
   (`xxxx-xxxx-xxxx`, shown once, 14 days; a new code replaces an unused one). The customer
   enters it on Forge's "Your hubs" page, which calls `POST /api/sites/transfer/accept {code,
   owner}`. The site is theirs from then on.
4. **The site keeps its name.** Hub keys, device keys, topics and history all name the site, so
   nothing is re-keyed and no reading is lost.
5. **The partner keeps access** to service the site until the owner removes it:
   `DELETE /api/sites/<site>/partner`.
6. **A site never handed over can be deleted** (a test, a lost job): `DELETE /api/sites/<site>`
   revokes every key in it, releases its hubs (their label codes can be claimed again) and drops
   the site. A handed-over site is its owner's: 409.

Forge: staff make an account a partner on /admin/installers. On a sketch's IoT core panel a
partner picks one of its sites, and the device key is made in that site.

`GET /api/sites?owner=` and `?partner=` list an account's sites. All of these take the
provisioning token: Forge checks which signed-in account may act on which site. The tables are
`site_owners` and `site_transfers` (code hashes only). A customer's own site (`forge-<hash>`) is
not in `site_owners`; it is theirs by its name.

## Flash an SD card

The hub image (`deploy/hub/image/`, how it is built: its README) is the same for every hub. A
card becomes one hub when we stock it: `factory.json` goes on the card's boot partition. Nobody
types a key, and nobody needs a terminal.

**Us, at the bench, once per hub:**

1. Write `microscale-hub-<version>.img.xz` to the card with Raspberry Pi Imager ("Choose OS" →
   "Use custom") or balenaEtcher. Pi 4 or Pi 5, a 16 GB card or larger.
2. Take the card out and put it back: the computer shows its boot partition (`bootfs`, with
   `microscale-hub.txt` on it).
3. `python tools/stock_hub.py --boot-dir /Volumes/bootfs --note "Pi 4 + ZB-GW04"` (on Linux the
   partition is under `/media/<you>/bootfs`). It refuses a folder that is not a hub card. Print
   the label it shows (serial + claim code), eject the card, put it in the hub.

**The partner, on site:**

1. Plug in the radios (Zigbee stick, Thread radio, LoRa Modem) and a network cable, then power.
2. Wait several minutes the first time: the hub fetches its programs (it needs the internet
   once), names itself after its serial and finds its radios. After that it starts in a minute
   and needs no internet.
3. Claim it on Forge with the code on its label (above). The hub collects its key by itself.
4. A radio added later is found when it is plugged in: no restart.

**Wi-Fi instead of a cable:** when writing the card, Raspberry Pi Imager's "Edit settings" →
"Configure wireless LAN" (and the Wi-Fi country). On Bookworm that is Pi OS's standard way: Imager
writes `firstrun.sh` on the boot partition and Pi OS applies it on the first start. A
`wpa_supplicant.conf` dropped on the boot partition does nothing on Bookworm (it uses
NetworkManager). The hub uses `wlan0` when no cable is plugged in at its first start.

**If it does not come up:** open `http://hub-xxxxxx.local/` (the serial from the label) from a
phone or laptop on the same network. While the hub is not running, that page says why: "waiting
to try again" (no internet yet: it tries every two minutes by itself). A card that was flashed but
never stocked has no serial to take its name from, so its page is at `http://raspberrypi.local/`
(or the name set in Imager) and says "no factory.json on the card": stock it as above and start
it again.

**SSH, as a fallback only.** It is off. To turn it on, put an empty file named `ssh` and a
`userconf.txt` (one line, `<user>:<hash>` from `openssl passwd -6`) on the boot partition, or set
user, password and SSH in Imager's "Edit settings" when writing the card. Then
`ssh <user>@hub-xxxxxx.local`, and `cd /opt/microscale-hub/deploy/hub && sudo ./hubctl status`.
`sudo python3 -m hub.firstboot status` (in `/opt/microscale-hub`) and
`journalctl -u microscale-hub` show what the boot service did.

### The LAN dashboard link

Setup prints the dashboard's link with its code into the journal, where nobody sees it on a hub
from the SD image. So the cloud link also tells the cloud the hub's name (`hub-xxxxxx.local`),
its address on the site's network and the code (`PUT /hub/lan`, after it logs in, when the address
changes, and every 6 hours). Forge shows the link on the hub's row in "Your hubs" and on the
partner's site, to the site's owner and its installer: `http://hub-xxxxxx.local/?token=…` and the
same by address, for phones that do not resolve `.local`. The code only opens the dashboard from
the site's own network. A hub that is released, or given a new card, loses its link until it
reports again.

### A re-flashed card

Re-flashing a hub's card wipes its factory secret and its key. In Forge, the hub's row has
**New card**: it gives a new `factory.json` for the same hub (`POST /hubs/stock/{serial}/reissue`).
Put it on the freshly flashed card's boot partition, as at stocking, and start the hub: it
collects a new key with it, and stays on its site with its serial, its label's claim code and its
devices. The old card's key is revoked at once (a connected session ends within the token's
lifetime). What lived only on the old card is gone: Zigbee and Thread devices pair again (their
networks are made afresh), the LAN dashboard gets a new code, and readings spooled while offline
are lost.

## Installing one by hand (the fallback)

1. Raspberry Pi OS Lite 64-bit, Docker (`curl -fsSL https://get.docker.com | sh`), this repo.
2. Either stock it (above) so it collects its own key, or issue a hub key directly
   (`POST /api/keys {"site": …, "device": "hub-01", "role": "hub"}`) into `config/hub.key`.
3. `cp deploy/hub/hub.example.yaml deploy/hub/config/hub.yaml`, set the interface, time zone,
   LoRa band and any schedules.
4. Plug in the radios, then `cd deploy/hub && ./hubctl setup`. It prints the radios it found and
   the LAN dashboard link with its code (`http://<hub>.local/?token=xxxx-xxxx-xxxx`).
5. `./hubctl status` shows what the cloud link sees: claimed or waiting, site, cloud up,
   spooled readings, children waiting for the cloud.

Still to come: Forge's "Add a hub" box (the customer types the label's code) and the partner
role (a partner claims hubs into the sites it looks after, and the customer can remove it).

## Radio detection

`hub/setup.py` asks each USB serial port what is there, in the radio's own protocol: our LoRa
Modem answers `{"hello":1}` (Modem firmware 0.1.1). An OpenThread RCP answers a Spinel version
query. An EmberZNet stick (ZB-GW04 v1.2, Sonoff Dongle-E) answers an ASH reset, and a Z-Stack
stick (Sonoff Dongle-P, CC2652) answers a ZNP ping. In `hub.yaml`, `ports:` names a radio that is
not found, and `skip_ports:` keeps setup off a port (an RS-485 adapter on a Modbus line).

A LoRaWAN concentrator (SX1302) is not probed: on SPI it cannot be told from anything else without
resetting it, and a USB CoreCell's STM32 uses an id (0483:5740) many boards share. It is declared
under `lorawan:` in hub.yaml; for a USB one setup finds the port by that id and keeps the other
probes off it (docs/lorawan.md).

## Not yet checked on hardware

Tested here: claiming (`tests/test_hub_claim.py`, the real API), the cloud link against the real provisioning API and two real brokers, with the
internet cut mid-test, a restart while offline, and reconnection (`tests/test_cloud_link.py`).
Also tested: setup's configs, the broker's passwords and ACL (real mosquitto), the scheduler, and
the compose file. The SD card's boot service (`tests/test_firstboot.py`, against a temp directory
standing for `/`, with docker, systemctl and hubctl stubbed). **Not yet run on a Pi:** the images
have not been built here (no Docker daemon on the dev machine); the SD-card image has never been
built or booted (the build downloads Raspberry Pi OS and Docker); OTBR's options and the Bluetooth pass-through for the Matter server; the
probes against real sticks; HEM in the bundle. The bench check is a Pi with a ZB-GW04, an
ESP32-H2 RCP and a LoRa Modem: pull the Ethernet cable, then check that switching, schedules and
HEM keep working and the readings arrive on reconnect.
