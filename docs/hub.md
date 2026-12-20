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

## Installing one (a partner, today)

1. Raspberry Pi OS Lite 64-bit, Docker (`curl -fsSL https://get.docker.com | sh`), this repo.
2. Issue a hub key: `POST /api/keys {"site": …, "device": "hub-01", "role": "hub"}` with the
   provisioning token. Put it in `deploy/hub/config/hub.key`.
3. `cp deploy/hub/hub.example.yaml deploy/hub/config/hub.yaml`, set the interface, time zone,
   LoRa band and any schedules.
4. Plug in the radios, then `cd deploy/hub && ./hubctl setup`. It prints the radios it found and
   the LAN dashboard link with its code (`http://<hub>.local/?token=xxxx-xxxx-xxxx`).
5. `./hubctl status` shows what the cloud link sees: site, cloud up, spooled readings, children
   waiting for the cloud.

The claim code (a hub claimed by the code on its label, no terminal) and the partner role are the
next part of step 1b. They need new tables in the provisioning database.

## Radio detection

`hub/setup.py` asks each USB serial port what is there, in the radio's own protocol: our LoRa
Modem answers `{"hello":1}` (Modem firmware 0.1.1). An OpenThread RCP answers a Spinel version
query. An EmberZNet stick (ZB-GW04 v1.2, Sonoff Dongle-E) answers an ASH reset, and a Z-Stack
stick (Sonoff Dongle-P, CC2652) answers a ZNP ping. In `hub.yaml`, `ports:` names a radio that is
not found, and `skip_ports:` keeps setup off a port (an RS-485 adapter on a Modbus line).

## Not yet checked on hardware

Tested here: the cloud link against the real provisioning API and two real brokers, with the
internet cut mid-test, a restart while offline, and reconnection (`tests/test_cloud_link.py`).
Also tested: setup's configs, the broker's passwords and ACL (real mosquitto), the scheduler, and
the compose file. **Not yet run on a Pi:** the images have not been built here (no Docker daemon
on the dev machine); OTBR's options and the Bluetooth pass-through for the Matter server; the
probes against real sticks; HEM in the bundle. The bench check is a Pi with a ZB-GW04, an
ESP32-H2 RCP and a LoRa Modem: pull the Ethernet cable, then check that switching, schedules and
HEM keep working and the readings arrive on reconnect.
