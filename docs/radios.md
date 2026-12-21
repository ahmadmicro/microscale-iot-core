# Radios: Zigbee, Thread and LoRa

*Design plan, 17 Dec 2026. For whoever builds the hub, the bridges and the Forge side. Nothing
here is built yet; "today" means what exists in this repo and in Forge on this date.*

Wi-Fi devices reach IoT core on their own. Three more radios are planned, so that a site can
use battery sensors, meshes that cover a whole building, and links that reach a farm or a
generator house a kilometre away:

| Radio | Range | Power | Network shape | Why we want it |
|---|---|---|---|---|
| **Zigbee** | 10–30 m a hop, meshed | coin cell / AA for years | mesh, needs a coordinator | cheap shop-bought sensors, switches, plugs; Forge battery boards |
| **Thread** (with **Matter**) | 10–30 m a hop, meshed | as Zigbee | IPv6 mesh, needs a border router | where Apple, Google and Amazon are going; one standard for phones and hubs |
| **LoRa** | 1–5 km urban, 10 km+ line of sight | years on batteries, few messages | star: nodes talk to a hub | tanks, gensets, solar sites, farms, estates — anything out of Wi-Fi reach |

Zigbee and Thread use the **same radio** (IEEE 802.15.4, 2.4 GHz): the ESP32-C6, ESP32-H2 and
the EFR32MG21 in our ZB-GW04 can each run either, by firmware. LoRa is a different radio
(Semtech SX126x/SX127x, sub-GHz).

---

## 1. What exists today

- **Wi-Fi devices** connect straight to the hosted broker with a **device key**
  ([device-keys.md](device-keys.md)): ESP32 Arduino library `firmware/arduino/MicroscaleIoT`,
  MicroPython SDK, and Forge's starter sketches (`iot_core` option, ESP32 only).
- **Zigbee, shop-bought, through an edge box.** A Pi or mini-PC per site runs Zigbee2MQTT with
  the ZB-GW04 (EFR32MG21) as coordinator, and `adapters/zigbee2mqtt_bridge.py` turns each paired
  device into canonical topics, one config row per device. Benched 3 Sep 2026 with Aqara
  sensors, plugs and switches (`catalog/zb-gw04.yaml`, `catalog/aqara-*.yaml`,
  `sonoff-zbmini`, `tongou-*`, `tuya-ts0505b`, `lonsonho-zb-rgbcw`). The edge box connects with
  the site's **edge token**, not a device key.
- **Matter, outward only.** `deploy/matter-bridge/` (matter.js) puts canonical devices *into*
  Apple Home, Google Home, Alexa and SmartThings. Nothing brings Matter or Thread devices *in*.
- **LoRa: nothing in IoT core.** Forge has a wiring sub-circuit `lora-sx1278-spi` (Ai-Thinker
  Ra-01). The store stocks Ra-01 and ATK-LORA-01 (SX1278, 433 MHz), AS62-T30 (433 MHz UART),
  and Ra-01SC (SX1262, 868/915 MHz). No LoRaWAN gateway is stocked.
- **Forge has no 802.15.4 parts.** No ESP32-C6 or ESP32-H2 in the parts library; the store's
  only Zigbee modules are a CC2530 module (an old chip with no Arduino Zigbee support) and an
  unnamed "long range" one. The ESP32-C6-MINI-1 has the same land pattern as the C3-MINI already
  in the library.

---

## 2. Rules every radio follows

1. **Everything ends as canonical topics** — `ms/<site>/<device>/<channel>/<metric>` with the
   v1.2 schema — so the dashboard, the historian, the Matter bridge and the planner never learn
   which radio a reading came over.
2. **A device behind a hub is a device in the site.** A Zigbee sensor, a Thread plug and a LoRa
   tank gauge each get their own `<device>` id, `$online`, and descriptor, exactly as a Wi-Fi
   device does. Its hub appears too, as a device of its own (`hub.*` metrics: radio channel,
   children count, uptime, mains/battery).
3. **One hub, one device key.** The hub trades its key for a token like any device. Children do
   not hold keys: the hub vouches for them. Revoking the hub's key takes its children off.
4. **No device-specific code in the cloud.** Per-model knowledge lives in the bridge config or
   catalog (as for Zigbee today), never in the API or broker.
5. **Standardise forward, translate backward.** Most Zigbee, Thread and LoRaWAN devices on the
   market here come from China, and many bend the standards (Tuya's Zigbee devices put their
   readings in a private cluster, 0xEF00; LoRaWAN sensors each have their own payload format).
   Devices **we** make speak the standard exactly: standard Zigbee clusters, Matter device
   types, LoRaWAN with a published payload decoder, and the canonical schema behind every hub.
   Devices we **don't** make are supported by translation (a catalog entry and a bridge row),
   graded by the catalog gate: *standard* (works as shipped), *translatable* (needs a converter
   we keep), *rejected* (cloud-only or unreadable).
6. **The hub works through power cuts.** In Nigeria the mesh's routers are mains devices and the
   grid goes out; the hub must ride through on a battery/UPS and keep queuing readings (the SDK
   spool already does this for adapters), and the plan must not assume mains routers are always
   there (see §7).
7. **Built for phones, speakers and AI software alike.** The same devices are used from a
   phone, by voice through a speaker, and by software such as Microscale HEM (see §6b). So every
   child device's descriptor says what it can do and whether it may be switched by software
   (HEM's never-shed loads), whatever radio it is on.

### Needed in the core for rule 3

Today a device-role JWT may publish only `ms/<site>/<device>/#`. A hub publishes for its
children, so it needs a **hub role**:

- `POST /api/keys` takes `role: "hub"`; `/api/token` then mints a JWT that may publish
  `ms/<site>/<hub>/#` **and** `ms/<site>/<child>/#` for the children it has registered, and
  subscribe to their `cmd` topics.
- Children are registered by the hub (`POST /api/hub/children` with the hub's token: child id,
  radio, model, radio address) and listed/removed by the owner. The broker takes each client's
  ACL from its JWT and nothing else, so the hub's token lists every child it has registered:
  registering or removing one returns a fresh token and the hub reconnects with it. A hub can
  never publish as a device it has not registered, a device of another hub, or another site.
- **Built 17 Dec 2026** (`historian/provision.py`, `tests/test_device_keys.py`, live check in
  `tests/test_emqx_acl.py`): a child id is unique in its site (never another hub's child, never a
  device with its own key, and no key can be issued for a child's id); a revoked hub's unexpired
  token cannot change children; replacing a hub's key keeps its children; at most 200 children a
  hub (`HUB_MAX_CHILDREN`; a 200-child token is about 15 KB, checked on EMQX 5.8). A removed
  child stays covered until the hub's next token, at most `DEVICE_TOKEN_TTL`.
- Child ids: `<radio>-<last 6 hex of the radio address>` unless the owner renames it
  (e.g. `zb-3f9a1c`, `th-0a77e2`, `lora-00b41f`, `lw-b2c3d4` for a LoRaWAN DevEUI).
- The existing edge-token path stays for boxes we install ourselves.

---

## 3. Zigbee

**Devices.** Shop-bought Zigbee 3.0 devices (already bridged), and Forge boards on the
ESP32-C6/H2 using the Arduino-ESP32 **Zigbee** library (core 4.0.0, Nov 2026). The library has
ready endpoint types — temperature, humidity, pressure, illuminance, occupancy, contact,
vibration, CO2, PM2.5, flow, wind, power outlet, on/off and dimmable lights, window covering,
door lock, thermostat, AC and DC electrical measurement, analog/binary/multistate I/O — plus a
sleepy battery sensor example, an OTA client and a **range extender** (router) example.

**Roles.** Battery boards are **end devices** (sleep, wake, report). Mains boards are
**routers**, which also extends the mesh. A dedicated **range extender** is a mains H2 or C6
board running only the router role.

**Hub side.** The coordinator radio (EFR32 with EmberZNet, as the ZB-GW04) under Zigbee2MQTT —
it knows thousands of shop-bought models, including the non-standard Tuya ones (its converters
decode the 0xEF00 data points) — and our existing bridge, now logging in with the hub
key. Forge devices use standard Zigbee clusters, so Zigbee2MQTT can read them without a model
file; we still ship a Microscale external converter so names, units and channels come out
exactly right.

**Pairing.** "Add a device" in the IoT core dashboard opens joining on that hub for 2 minutes
(`zigbee2mqtt/bridge/request/permit_join`), shows what joined, and asks which canonical
device it is. Joining closes again after.

**Built 20 Dec 2026 (step 5, first half).** `adapters/zigbee2mqtt_bridge.py` hub mode: one hub key
(`sdk/iotcore/hub.py` trades it for a token, renews at 80 % of its life, registers children),
devices read from `zigbee2mqtt/bridge/devices` and registered as `zb-<last 6 hex>` (config rows
are optional overrides by `ieee:` or `name:`), one reconnect per batch with the token that covers
them; a device another hub holds is refused once and left alone. The hub publishes `$meta` (role
gateway), `$online` (with a will), `hub.children` and `hub.permit_join` (seconds left, writable).
Child descriptors carry `via`, `radio`, `address` (schema v1.3). Dashboard: a `pair` card ("Add
a device") names its hub; it opens joining, counts down, and lists the hub's devices and what
joined. Tests: `tests/test_zigbee2mqtt_hub.py` against the real provisioning API, a broker and
a fake Z2M.

**Built 20 Dec 2026 (step 5, second half).** The Microscale converter is made per design: Forge
derives it from the stored sketch (`src/lib/render/zigbee-converter.ts`, Forge commit 05f165cb)
and serves it at `/api/render/firmware/<id>.zigbee.mjs`; the firmware card links it with where it
goes (`data/external_converters/`). Each endpoint is named after its part, so Z2M reports
`temperature_dht22`, `state_relay_4ch_1`, and so on (checked: both test converters load in
zigbee-herdsman-converters 26.144.0). The bridge maps an expose that carries an endpoint to the
channel of that name (`ms/<site>/<dev>/dht22/environment.temperature`), lists one channel per
part in `$meta`, and sends a relay write on a channel as `state_<channel>`. A labelled analog or
on/off input (soil moisture, a float switch) has no canonical metric yet and is withheld.
Tests: `test_a_forge_board_publishes_each_part_on_its_own_channel`.

**Hub keys deployed 20 Dec 2026** to iot.microscale.net (`historian/provision.py`, `api.py`,
`tools/mint_token.py`; api container rebuilt; `role` column and `hub_children` table created on
first use). Live check with throwaway `selftest` keys: a hub key logs in as `hub`, registers a
Zigbee child and gets a token covering it; a device key is refused (403).

Still to do: naming a joined device, the bench check with a ZB-GW04 and a C6 board.

**Forge.** ESP32-C6-MINI-1 and ESP32-H2-MINI-1 parts and core blocks;
`create_firmware_sketch` gets `radio: zigbee` (role picked from the power source: battery → end
device, mains → router); parts map to endpoint types the way the starter-code pin resolver maps
pins (DS18B20/SHT → temperature, relay → power outlet, INA226 → DC electrical, PIR →
occupancy, reed → contact); the build guide gets a pairing step. A **range extender** design in
Forge (H2 on USB power) is our first board of this kind.

---

## 4. Thread (and Matter)

**What it takes.** Thread moves IPv6 packets; what a device *is* comes from **Matter** running
on top. So bringing Thread devices into IoT core needs, on the hub:

1. an **OpenThread Border Router** (OTBR) with an 802.15.4 radio running **RCP** firmware
   (an ESP32-H2 with Espressif's `ot_rcp`, or an EFR32 with an OpenThread RCP image);
2. a **Matter controller** that commissions devices and reads their clusters — the matter.js
   based Matter server that Home Assistant moved to in 2026 (the Python Matter server was
   archived in June 2026), the same library our outward `matter-bridge` already uses;
3. a new bridge, `matter_controller_bridge`, mapping Matter clusters to canonical metrics
   (OnOff → `device.relay`, Temperature Measurement → `environment.temperature`,
   Electrical Power Measurement → `electrical.*`, Power Source → `device.battery`, …).

Matter devices on **Wi-Fi** come in through the same controller, without the border router.

A **certified** Matter device is standard by definition, so Thread/Matter is where shop-bought
devices need the least translation. Thread devices sold without Matter (a vendor's own app and
protocol over Thread) are not supported.

**A second radio.** Zigbee and Thread at the same time on one radio ("multiprotocol") has been
unreliable, and Home Assistant stopped recommending it; Sonoff now offers a MultiPAN image
again for its EFR32MG21 dongle, but we treat that as unproven. **The hub carries two
802.15.4 radios**: one Zigbee coordinator, one Thread RCP.

**Forge devices.** The Arduino-ESP32 **Matter** library runs Matter over Thread on the C6 and
H2 (`MatterCHIPoBLEThread`, `MatterOnNetworkThread`), and plain Thread through the
**OpenThread** library.

- *Certification.* A device sold as Matter needs CSA membership and certification testing
  (per product) for Apple and Google Home to accept it without warnings. Uncommissioned
  development certificates (test vendor id `0xFFF1`) work with **our own** controller. So:
  Forge Thread boards are commissioned into the customer's IoT core hub by default; selling
  them as Matter for phones is a later, per-product decision with a cost.
- Commissioning needs BLE on the device and a phone or the hub to hand over the Thread network
  key; the hub can do it (the controller holds the dataset), so no phone app is required.

**Forge.** Same C6/H2 parts; `create_firmware_sketch` gets `radio: thread` (Matter device types
from the same part mapping as Zigbee); the build guide's pairing step shows the Matter QR code.

---

## 5. LoRa

Two tiers, because they serve different customers:

### 5a. Microscale LoRa link (first)

For Forge boards, using the LoRa modules we already stock. A **LoRa hub** (ESP32 + SX1262 or
SX1278, on Wi-Fi or Ethernet, holding a hub device key) listens; **LoRa nodes** (any Forge MCU +
the same radio) send short frames:

```
| ver | node id (4) | seq (4) | n readings | [metric id (1) | value (float or scaled int)]… | MIC (4) |
```

- **Encrypted and signed per node** (AES-128 CTR + CMAC with a per-node key the hub issues when
  the node is added — LoRaWAN's own construction, small enough for an ATmega). The sequence
  number stops replays.
- **Metric ids** are a fixed table of canonical metrics (one byte instead of a string), so a
  reading is a few bytes and airtime stays short.
- **Commands down** (relay, set-point) go in the receive window after a node's uplink, as
  LoRaWAN class A does: a sleeping node is never woken by the hub.
- Library: **RadioLib** (SX126x and SX127x on Arduino, ESP32 and ATmega), so one firmware path
  covers the Ra-01 and Ra-01SC.
- Forge: `create_firmware_sketch` gets `radio: lora` (node or hub). A hub design (ESP32-C3-MINI +
  Ra-01SC, USB-C, a proper antenna on SMA or u.FL) and a node reference design (battery,
  deep-sleep) go into the library.

**Built 20 Dec 2026 (step 6, software).** The spec is `docs/lora-link.md`.
- **Frames and crypto:** `sdk/iotcore/lora.py`.
- **Bridge:** `adapters/lora_bridge.py`, on the hub key, with `add-node`.
- **Node library and modem:** `firmware/arduino/MicroscaleLoRa`.
- **Metric ids:** `schema/canonical/lora-ids.yaml`, frozen.
- **Checks:** the C++ core is checked against FIPS-197, RFC 4493 and the Python, byte for byte.
  The node and the modem compile for an ESP32-C3.
- **Boards:** an ATmega328 does not fit RadioLib, so LoRa nodes are ESP32, RP2040 or Mega class.

Still to do: the bench check with two Ra-01SC boards, and the Forge `radio: lora` sketches and
reference designs.

### 5b. LoRaWAN (later)

For shop-bought LoRaWAN sensors (water meters, tank levels, soil, GPS trackers) and large
sites: an **8-channel gateway** (SX1302 concentrator, e.g. RAK or Dragino), the open-source
**ChirpStack** network server (MIT licence: it keeps each LoRaWAN device's keys, admits devices
when they join, drops the copies of one message heard by several gateways, decrypts it, sets
each device's data rate, and publishes the decoded reading on MQTT — the part of LoRaWAN that
is neither radio nor our schema) (on the hub, or one instance on our VM for all customers), and a
`chirpstack_bridge` mapping each device profile's decoded payload to canonical metrics — the
same one-row-per-device pattern as Zigbee. RadioLib also speaks LoRaWAN, so Forge nodes could
join a LoRaWAN network later without new hardware.

**Built 21 Dec 2026 (step 8, software; no gateway or sensor run yet).** The guide is
`docs/lorawan.md`.
- **Bridge:** `adapters/chirpstack_bridge.py`, on the hub key: ChirpStack v4's MQTT events (up,
  join, status; JSON) to canonical topics. Each sensor is a child `lw-<last 6 hex of its DevEUI>`
  (new radio `lorawan` in the provisioning API's `RADIOS`). Uplink time kept, fCnt and
  deduplication-id dedupe, signal from the best gateway, battery from status events. Commands only
  for points a row declares writable, queued as ChirpStack downlinks and acked when the device
  reports the new state. `add-device` creates a sensor in ChirpStack from its label (TR005 QR)
  through ChirpStack's REST API; the AppKey is never logged.
- **Table:** `schema/lorawan-profiles.yaml`, a row per family, found by the ChirpStack device
  profile's name: temperature/humidity, tank level, soil, door contact, GPS tracker, relay
  (Dragino and Milesight models). Unknown fields are logged once, never guessed.
- **Schema v1.5:** `level.distance`, `level.fraction`, `soil.moisture`, `soil.temperature`,
  `soil.conductivity`, `position.latitude`, `position.longitude`, `device.snr`.
- **Hub:** compose profile `lorawan` (sx1302_hal packet forwarder, ChirpStack Gateway Bridge,
  ChirpStack with Postgres and Redis, its REST API, the bridge; EU868 configs in
  `deploy/hub/config/lorawan/`) and `lorawan-cloud` (the gateway side only, to one ChirpStack on
  our VM: configured, not deployed). The concentrator is declared in hub.yaml (`lorawan:`); setup
  finds a USB CoreCell's port by its USB id.
- **Checks:** `tests/test_chirpstack_bridge.py` against the real provisioning API and a live
  broker, with ChirpStack events written from its documented schema (not captured from a live
  server).

Not checked: no gateway, sensor or ChirpStack has been run (no images pulled or built); the
table's field names and the relay downlink bytes are from the makers' decoders and manuals; the
HAT reset GPIO on a Pi 5.

### Frequency: Europe's rules

Nigeria uses the same LoRa bands as Europe (Ahmad, 17 Dec 2026). So:

- **868 MHz (EU868) is the band for everything we make and sell**, and for LoRaWAN: 863–870 MHz,
  with Europe's short-range-device limits — 25 mW (14 dBm) e.r.p. and a 1 % duty cycle in the
  868.0–868.6 MHz sub-band where LoRaWAN's default channels sit, 500 mW and 10 % in
  869.4–869.65 MHz. A node on 1 % may transmit 36 s an hour; the frame in §5a and the send
  interval are sized to that, and the firmware enforces it.
- **433 MHz** (433.05–434.79 MHz) is also licence-exempt under the same rules but only at
  **10 mW e.r.p.** The Ra-01, ATK-LORA-01 and AS62-T30 we stock are 433 MHz parts that can put
  out 100 mW; used in a product they must be turned down to 10 dBm. New designs use the
  **Ra-01SC (SX1262)** on 868 MHz with an 868 MHz antenna; Forge's `lora-sx1278-spi` sub-circuit
  gets an 868 MHz SX1262 sibling and a note on the 433 MHz power limit.
- **Buy EU868 variants.** Chinese LoRaWAN sensors and gateways are sold in US915, AS923 and
  EU868 versions that look identical; only EU868 works here.
- Type approval by the NCC still applies to each radio product we sell.

---

## 6. The hub

One box, radios added as the site needs them:

| Radio | Part | Software on the hub |
|---|---|---|
| Zigbee coordinator | EFR32MG21, EmberZNet NCP (ZB-GW04, benched) | Zigbee2MQTT + `zigbee2mqtt_bridge` |
| Thread | second 802.15.4 radio as RCP: ESP32-H2 (`ot_rcp`) or EFR32 (OpenThread RCP) | OTBR + matter.js Matter server + `matter_controller_bridge` |
| LoRa (5a) | SX1262 module (Ra-01SC) | Microscale LoRa receiver + bridge |
| LoRaWAN (5b) | SX1302 concentrator | packet forwarder + ChirpStack + `chirpstack_bridge` |

- **Computer:** a Linux board (Pi-class) — Zigbee2MQTT, OTBR, the Matter server and ChirpStack
  are all Linux software. Candidate: Pi 4 / Pi 5 / CM-based carrier; the Wuya MT7688 OpenWrt
  board is too small for the Matter server. To choose after a bench (RAM: the matter.js server
  uses more than the Python one, a concern on 1 GB boards).
- **Uplink:** Ethernet first, Wi-Fi second; logs in with its hub key over WSS 443 (8883 is
  closed on our VM).
- **Power:** 5 V with a battery (18650 pack + charger, or a DC UPS) for several hours of outage;
  reports `hub.mains` and its battery as metrics so the planner knows.
- **Antennas:** each radio its own antenna, the 2.4 GHz ones apart from each other and from Wi-Fi.
- **A smaller hub later:** for sites with only Forge devices, Espressif's two-chip gateway
  (ESP32-S3 for Wi-Fi + ESP32-H2 radio, the Arduino `Zigbee_Gateway` example) or an ESP32 +
  SX1262 LoRa hub is cheaper than a Linux box. It cannot run Zigbee2MQTT's device database, so
  it does not take shop-bought devices.
- **The speakerphone as a hub.** Our speakerphone is an ESP32-S3, the Wi-Fi half of Espressif's
  two-chip gateway. With an ESP32-H2 beside it, it can be the Zigbee coordinator **or** the
  Thread border router for a home — **Zigbee first** (Ahmad, 17 Dec 2026), Thread later (as Echo speakers and the HomePod mini are), with no box on a
  shelf. Like the smaller hub above it takes only standard devices — which suits the aim of
  standardising; the Linux hub remains the one for sites full of shop-bought devices.
- **Range extenders:** Zigbee — the router board in §3. Thread — every mains Thread device is a
  router already; a dedicated extender is the same H2 board with Thread router firmware.
  LoRa — none needed at these ranges; a second hub covers a second area.

### 6a. The hub as a product (Ahmad, 17 Dec 2026)

**Sold by us, installed by partners.** Sites range from a home to an estate, and where the hub
sits, how it reaches the internet and how long it must ride through an outage depend on the
partner and the product. It must **keep working locally** when the internet is down. It comes
both as a **bought Pi-class board in our case** and as **our own board designed in Forge**.

What follows from that:

- **One software image, several hardware variants.** The same hub image runs on every variant;
  it finds its radios (USB, or on-board on our own board) and enables only those services.
  Variants differ in radios, uplink (Ethernet, Wi-Fi, 4G modem), battery and case (shelf, wall,
  DIN rail), so partners pick per site rather than us building one box for everyone.
- **Local first.** On the hub: a local MQTT broker that every bridge publishes to, the **HEM
  kernel** (it already runs on a gateway without the planner), schedules, and a LAN copy of the
  dashboard. The hub forwards to iot.microscale.net with its hub key and takes cloud commands
  back. With the internet down, switches, schedules and HEM's protections keep running and
  readings queue (the SDK spool); when it returns, the queue replays marked `q:stale`. The
  planner and voice need the internet; the dashboard says so instead of failing silently.
- **A command from the cloud and a local one can clash** while offline: both are holds with a
  priority and an expiry (`by`, `prio`, `ttl`), so the newest hold of the higher priority wins on
  reconnect; nothing is applied twice.
- **Partners, not us, commission.** The partner's tools must make a site without a terminal: a
  hub claimed to a customer's account by a code on its label, the radios found automatically,
  devices added from the dashboard (§3 pairing), and a site check that tests every radio, the
  uplink and a power-cut ride-through before handover. Today's installer guide assumes SSH and
  Docker; it becomes the fallback, not the path.
- **Partner accounts.** A partner issues and manages hub keys for its customers' sites and sees
  their health; the customer owns the site and can revoke the partner. (Needs a partner role in
  the provisioning API alongside the hub role in §2.)
- **Battery and ride-through are a variant choice**, stated on each variant's spec sheet
  (hours at its radios' load), not a single target.
- **The ESP32 hubs** (the speakerphone, the small hub) keep local switching and schedules for
  their own devices but do not run HEM; a site that needs HEM offline needs the Linux hub.

### 6b. Who uses the devices

- **Phones:** the IoT core dashboard, and Apple Home / Google Home / Alexa through the outward
  Matter bridge (`deploy/matter-bridge/`). A phone command becomes a **hold**, so HEM plans around
  it instead of fighting it.
- **Speakers:** our speakerphone takes a spoken request and sends it to HEM's `/ask` (goals:
  "make the batteries last till morning") or straight to a device (switch the pump off). Voice
  answers need the readings to have names a person says — each child device gets a room and a
  spoken name at pairing.
- **AI software:** Microscale HEM reads the canonical topics and commands devices as holds,
  whatever their radio. A LoRa or sleepy Zigbee device cannot act on a command at once (it hears
  it after its next report), so its descriptor says how late a command can be, and HEM must not
  count on it for fast load-shedding.

### 6c. Home Assistant boxes

Supported (Ahmad: "if not too costly"), and it is cheap because HA already does the radio work:

- **One add-on, one bridge.** A "Microscale IoT core" Home Assistant add-on (a Docker image and
  an add-on manifest) runs `home_assistant_bridge`: it reads HA's state stream over its
  WebSocket API and publishes each chosen entity as a canonical device, logging in with a **hub
  key**. Commands come back as HA service calls (`switch.turn_off`, …) and are published as
  holds, as from any phone.
- **Every radio HA has comes with it** — ZHA or Zigbee2MQTT, Thread/Matter, Wi-Fi integrations —
  because the bridge maps HA's own device classes and units (`sensor` + `device_class:
  temperature` + °C → `environment.temperature`), not radio messages. One mapping table, kept in
  the repo, replaces per-radio work on these boxes.
- **What it does not get:** our catalog grading of the devices behind HA, and anything HA
  itself cannot read. The customer chooses which entities go to IoT core; nothing is sent by
  default.
- Cost: an add-on package, one bridge, the class→metric table and its tests — smaller than any
  single radio's hub work in §8, so it goes in early (step 5b).

**Built 20 Dec 2026 (step 5b).** `adapters/home_assistant_bridge.py` on a hub key, over Home
Assistant's WebSocket API. Choosing (Ahmad): the customer puts the HA label **Microscale** on a
device (every entity it has that the table knows, not its config entities) or on one entity;
labels added or removed later are picked up live. Each HA device is a child `ha-<last 6 hex of
HA's device id>`; a device-less entity is a child of its own; a metric a device has twice gets a
channel per entity (`l1`, `l2`). The table is `schema/ha-classes.yaml` (sensors: temperature in
°C/°F/K, humidity, pressure, light, CO₂, power, energy, voltage, current, power factor, frequency,
flow, water, battery, signal; binary sensors: motion/occupancy/presence, door/window/opening,
moisture, power; switch, light and input_boolean as `device.relay`). Anything else is left out
and named in the log. Climate, covers, fans and dimming are not sent yet (Ahmad: on/off first).
Commands: `device.relay` -> `<domain>.turn_on/off`, acked ok when HA reports the state,
`unreachable` after 10 s, `device_error` if HA refuses, `not_writable` / `out_of_range` at once;
`device.name` renames the device in HA. A person's switch change in HA (a change carrying an HA
user other than the bridge's own) is a hold on `<point>/hold`, `{v, by: "home-assistant:<name>",
until: now + 60 min, prio: 90}` — the Matter bridge's hold topic; a wall switch or automation is
a reading only. The add-on is `deploy/ha-addon/` (`homeassistant_api` only; options hub key,
label, hold minutes; `build.sh` fills its `app/` from the repo). Checked: 12 tests against a
simulated HA; a real Home Assistant 2026.12.3 (Docker, demo devices) end to end — labelled
devices registered, °C reading, a command switched the light and was acked, a second user's
switch made a hold named after them, a rename reached HA; the add-on image builds on HA's
aarch64 base image. Not done: a real HA box with a Zigbee sensor (bench), and publishing the
add-on (a GitHub add-on repository or prebuilt images: needs Ahmad's word).

**Built 20 Dec 2026 (step 7, iot-core part).** `adapters/matter_controller_bridge.py` on a hub key,
speaking the WebSocket API of the **matter.js Matter server** (`matter-server` on npm, 1.6.2;
the Python Matter server it replaces was archived in June 2026; same API, so Home Assistant's
own Matter add-on is the same program). One table, `schema/matter-clusters.yaml`, maps Matter
clusters to canonical metrics: OnOff → `device.relay` (writable), temperature, humidity,
pressure, illuminance, occupancy, CO₂, battery, electrical power/energy, and BooleanState as
contact or leak by device type. Each Matter node is a child `th-<6 hex>` on Thread, `mt-<6 hex>`
on Wi-Fi or Ethernet (new API radio `matter`); a Matter *bridge* gives one child per device
behind it. Commands are acked when the device reports the new state; `device.name` writes the
device's NodeLabel. No holds: Matter does not say who pressed a switch.
*Pairing:* schema **v1.4** adds `hub.pair_code` — the dashboard's pair card (`matter: true`) has
a box for the 11-digit code or the QR text; the hub hands the server the Thread network (from
the OTBR's REST API) and Wi-Fi, then commissions. Refusals: `invalid_code`, `wrong_code`,
`not_found`, `unreachable`, `untrusted` (new ack codes). *Found on the way:* the server refuses
devices with **test certificates** unless it runs with `--enable-test-net-dcl`; Forge boards
carry test certificates (§4), so the hub's server runs with it.
*Checked:* 11 tests against a simulated server; the full suite (300 passed); end to end on this
Mac against the real matter.js server and a matter.js virtual plug + temperature sensor
(on-network, no radio): a wrong code refused `invalid_code`, the right code paired (91 s, most
of it finding the device on the Mac's network), readings, a command acked in 0.1 s, a switch
at the device a reading only, a rename written to the device's NodeLabel; and the same again
from the dashboard in a browser. *Not done:* the OTBR on an ESP32-H2 radio and a Thread device
paired over Bluetooth (bench); the hub image that runs the three programs (step 1b); the Forge
`radio: thread` sketches (since built: Forge c5c31439, compiled for the C6 and H2 on 4.0.0).

**Built 20 Dec 2026 (step 1b, first part: the cloud link and the hub bundle).** See docs/hub.md.
`hub/cloud_link.py` is the one program on a hub that talks to the cloud. It holds the hub key and
answers the bridges on a local copy of the provisioning API, so the bridges run unchanged and a
device paired offline is a child at once (the cloud's id rule, now also in
`iotcore.hub.child_id`). It spools readings on disk and replays them `q:stale`, takes cloud
commands on a clean session with ids deduplicated, keeps commands made on the hub on the hub,
owns the hub's `$meta`/`$online`, and keeps a LAN copy of the dashboard. `deploy/hub/` holds
the bundle: the hub's mosquitto (users `hub` and `dashboard`, the LAN code), the cloud link,
`hub/scheduler.py`, the LAN dashboard, and profiles for Zigbee, Thread/Matter, LoRa and HEM.
`hub/setup.py` (`./hubctl setup`) finds the radios by asking each serial port in its own
protocol (LoRa Modem hello, Spinel, ASH, ZNP) and writes every config. *Found on the way:*
RadioLib 8.0 changed `begin()` and dropped the packet callbacks, so MicroscaleLoRa does not build
on it. The library (0.1.1) now depends on `<8.0.0`, and Forge's sketches name 7.7.1.
*Checked:* the bench check simulated with the real provisioning API and two real brokers
(`tests/test_cloud_link.py`): internet cut, local switching, a device paired offline, a restart
offline, reconnection, stale replay in order, no command run twice. Also checked: the hub
broker's passwords and ACL on a real mosquitto, the scheduler, and the compose file. The full
suite: 314 passed.
*Not done:* the images built and run on a Pi with real radios (bench); the claim code and the
partner role (new tables: SQL first); the flashable SD-card image.

**Built 21 Dec 2026: the flashable SD-card image** (docs/hub.md "Flash an SD card";
`deploy/hub/image/`). One image for every Pi 4 / Pi 5 hub: `build.sh` customises the official
Raspberry Pi OS Lite 64-bit (Bookworm) image (loop-mount + chroot), installs Docker and the
compose plugin, puts the bundle in `/opt/microscale-hub` and enables a boot service. No hub's
secrets are in the image: `tools/stock_hub.py --boot-dir` writes `factory.json` on the card's boot
partition at stocking time, and the boot service (`hub/firstboot.py`) moves it to the config
folder (mode 600), deletes it from the FAT partition, names the Pi after the serial
(`hub-xxxxxx.local`), and runs `./hubctl setup`. A USB radio plugged in later runs setup again
(udev rule + a ten-minute timer). A card that was never stocked shows why on a status page on
port 80, with no restart loop; no internet on first start is retried every two minutes. Wi-Fi:
Imager's OS customisation (`firstrun.sh`). SSH off; a partner turns it on with `ssh` +
`userconf.txt` on the boot partition. *Checked:* the boot service against a temp directory
standing for `/` with docker, systemctl and hubctl stubbed (factory moved, mode 600, removed from
the boot partition, hostname, second boot a no-op, no factory = error state not a loop, hot-plug
rescan, retry after a failed setup), `stock_hub --boot-dir`, and `build.sh --check`. *Not
checked:* the image has never been built (it needs the Raspberry Pi OS download and Docker's
packages) or booted on a Pi; Imager's Wi-Fi settings on our custom image; udev's events from real
sticks. *Not done:* the LAN dashboard link reaches nobody without SSH (Forge should show it).

---

## 7. Things that are easy to miss

- **Power cuts break meshes.** Zigbee and Thread routers are mains devices; when the grid goes,
  battery end devices lose their parents and rejoin when it returns. Put at least one
  battery-backed router (or the battery-backed hub) within reach of every battery sensor, and
  show "lost parent" per device on the dashboard rather than "offline".
- **Wi-Fi channel vs 802.15.4 channel.** Zigbee channels 11–24 overlap Wi-Fi 1, 6 and 11. The
  hub picks the 802.15.4 channel away from the site's Wi-Fi (Zigbee 15/20/25, Thread likewise)
  at setup and records it.
- **One radio, one network.** Zigbee and Thread on separate radios (§4); never both on one
  ESP32-C6 that is also doing Wi-Fi — Espressif's own gateway design uses two chips for this.
- **Keys and resets.** A factory-reset Zigbee or Thread device must leave cleanly (Zigbee
  `leave`, Matter decommission) and the hub must drop the child from the ACL.
- **Firmware updates** — see §7a; needed before customers have devices in walls.
- **Time.** LoRa nodes and sleepy end devices have no clock; the hub stamps readings on receipt
  and marks late-spooled ones `q:stale` as the SDK does.
- **Batteries.** Every battery device reports `device.battery` (its own cell, schema v1.2).
- **Certification and approval.** Zigbee: none needed to work with Zigbee2MQTT or Home
  Assistant. Matter: CSA certification per product to be accepted by Apple/Google. Radio
  type-approval in Nigeria (NCC) applies to every radio product we sell, Wi-Fi included —
  check what our existing Wi-Fi products already carry.
- **Arduino core 4.0.0.** The Zigbee, Matter and OpenThread libraries need it; the Forge build
  machine has 3.0.1. Our Wi-Fi setup page (WiFiManager), the MicroscaleIoT library and every
  template must be re-compiled on 4.0.0 before Forge switches.
- **Partitions.** Zigbee sketches need the "Zigbee 4MB with spiffs" partition and a Zigbee mode
  (end device or coordinator/router) set in the board options — the starter sketch's header must
  say so, as it does for Minimal SPIFFS today.
- **Forge's 2.4 GHz layout rules** (antenna at the board edge, keep-out) apply to the C6/H2
  modules exactly as to the C3; LoRa needs an SMA/u.FL antenna, matched to the band, never a
  bare wire on a product.

### 7a. Firmware updates (proposal)

Extends [ota.md](ota.md) (families A–C) to the new devices. The same rules throughout: **signed
images** (our key; a device refuses anything else), **never update without a way back**
(two app partitions and a health gate, as family C), every device reports its version as
`device.firmware`, **one canary per site** for a day before the rest, and **never update on a low
battery or while the site is on backup power**. The hub keeps the images, so a site downloads
each one once.

| Family | Devices | How |
|---|---|---|
| D | Forge Zigbee boards (C6/H2) | The standard Zigbee OTA cluster (the Arduino library's OTA client). The hub serves our signed images through Zigbee2MQTT's OTA index, so Home Assistant / Zigbee2MQTT users get the same updates. Battery devices fetch slowly by design (minutes to hours); that is fine |
| E | Forge Thread/Matter boards | Matter OTA: the device is an OTA *requestor*, the hub's Matter controller the *provider*. Certified products can also publish through the CSA's ledger so phones' hubs update them |
| F | Forge LoRa nodes | **No updates over LoRa** (an image would take hours of airtime and break the duty cycle). Instead: everything a customer might want changed — send interval, thresholds, calibration — is a **setting sent down** after an uplink, so code updates are rare; when one is needed, an ESP32-based node updates over **Bluetooth from a phone** on site (a page in the IoT core app), others over USB |
| G | Forge Wi-Fi Arduino sketches | Today none. Add HTTPS OTA from the hub/IoT core with the same health gate, using Arduino's `Update` + rollback |
| — | Shop-bought devices | As family B: pin what we benched; update only to fix a live defect, then re-bench |

### 7b. Matter certification: when it pays

Only products sold for **phones' own hubs** (Apple/Google/Alexa) need it; a Forge Thread device
working with our hub or a customer's Home Assistant does not. Costs found (Dec 2026; sources
disagree, confirm with the CSA before budgeting): Adopter membership **about $7,000 a year**
(one source says $20,000), **$2,000–3,000 per product** in CSA fees, plus the test lab's own quote;
or the **certificate transfer** route — rebranding a product another member certified — about
**$2,500 per product plus $500 a year**. Espressif sells pre-certified Matter modules (ZeroCode)
and pre-negotiated lab prices, which lower the first product's cost.

**Rule:** certify a product when its forecast first-year margin is at least **twice** the fixed
cost (membership share + CSA fee + lab quote). At $10 margin a unit and about $12,000 fixed for
a first product, that is about **2,400 units in the first year**; the second product, sharing the
membership, needs far fewer. Below that, sell it working with our hub and Home Assistant.

---

## 8. Order of work

Each step ends with a check that runs without anyone's word on it.

| # | Work | Repo | Check |
|---|---|---|---|
| 1 | Hub role for keys; child registration; broker ACL for hubs | iot-core | tests: hub can publish for its children, not for others; revoking the hub drops them |
| 1b | Hub image: local broker, bridges, HEM kernel, LAN dashboard, cloud forwarding with the hub key; claim code; partner role | iot-core | internet cut on the bench: switches, schedules and HEM keep working, readings replay on reconnect, no hold applied twice |
| 2 | Arduino core 4.0.0 on the Forge build machine; re-compile every template and the IoT core library | forge | arduino-cli compile of all templates on 4.0.0 |
| 3 | ESP32-C6-MINI-1 and ESP32-H2-MINI-1 parts + blocks | forge | footprint tests, `exposed-pad-vias`, JLC placement fit |
| 4 | `radio: zigbee` starter sketches; range-extender design | forge | compile for C6 and H2; part→endpoint mapping test |
| 5 | Zigbee bridge on the hub key; Microscale Zigbee2MQTT converter; dashboard "Add a device" | iot-core | round trip against simulated Z2M, then real ZB-GW04 + a C6 board on the bench |
| 5b | Home Assistant add-on + `home_assistant_bridge` (hub key) | iot-core | class→metric table tests; a real HA box with one Zigbee sensor end to end |
| 6 | Microscale LoRa link: RadioLib node + hub firmware, frame format, bridge | iot-core + forge | frame/crypto tests; duty-cycle limit test (EU868 1 %); two Ra-01SC boards on the bench |
| 7 | Thread: OTBR + Matter server on the hub; `matter_controller_bridge`; `radio: thread` sketches | iot-core + forge | a C6/H2 Matter-over-Thread board commissioned by the hub, readings on canonical topics |
| 8 | LoRaWAN: gateway + ChirpStack + `chirpstack_bridge` | iot-core | one shop-bought LoRaWAN sensor end to end. *Software built 21 Dec 2026 and tested on simulated ChirpStack events (docs/lorawan.md); the end-to-end check with a real SX1302 gateway and sensor is not done.* |

Hardware for the bench: 2–3 ESP32-C6 and 2 ESP32-H2 dev boards, a second ZB-GW04 (or an H2 for
the Thread RCP), 2 Ra-01SC modules with 868 MHz antennas, a Pi-class board, later one SX1302 gateway.

---

## 9. Open questions

Answered 17 Dec 2026 (Ahmad): LoRa band = Europe's (§5); shop-bought devices are mostly Chinese
and often non-standard, so we standardise what we make and translate the rest (§2 rule 5);
customers use phones, and speakers and AI software (the speakerphone, Microscale HEM) are users
too (§6b).

Answered 17 Dec 2026 too: the speakerphone hub does **Zigbee first**; Home Assistant boxes are
supported (§6c); firmware updates as proposed in §7a; Matter certification by sales volume (§7b).

Answered 17 Dec 2026 as well: the hub (§6a); ChirpStack — one on our VM for small sites, one
on the hub where the internet is unreliable (§5b); firmware updates as proposed (§7a).

Still open:

1. **Hub variants to build first** — which radios, uplink and case the first partners need.
2. ~~**Partner role** in the provisioning API and the partner's view of its sites (§6a).~~ Built
   20 Dec 2026: the partner sets a site up and hands it over with a code (docs/hub.md "Partners").

---

## Sources

- Matter certification costs: https://csa-iot.org/wp-content/uploads/2025/02/Adopter-Membership_One-Pager_2025.pdf ;
  https://docs.aws.amazon.com/prescriptive-guidance/latest/strategy-matter-standard/fa-qs.html ;
  https://matter-smarthome.de/en/development/how-the-matter-certification-works/ ;
  https://docs.zerocode.espressif.com/docs/certification/matter_certification

- Arduino-ESP32 libraries `Zigbee`, `Matter`, `OpenThread` (release 4.0.0, 19 Nov 2026):
  https://github.com/espressif/arduino-esp32/tree/master/libraries
- Home Assistant moving its Matter server to matter.js (23 Jun 2026):
  https://www.home-assistant.io/blog/2026/06/23/the-matter-upgrade-youve-been-waiting-for/ ;
  https://github.com/matter-js/python-matter-server
- EFR32MG21 as a Thread RCP / MultiPAN:
  https://sonoff.tech/en-it/blogs/news/multiprotocol-is-not-dead-zbdongle-e-revives-zigbee-thread-potential ;
  https://community.home-assistant.io/t/sonoff-zbdongle-e-with-openthread-rcp/717730
- LoRaWAN regional parameters and the by-country list:
  https://thethingsnetwork.org/docs/lorawan/regional-parameters/eu868 ;
  https://www.thethingsnetwork.org/docs/lorawan/frequencies-by-country/ ;
  NCC frequency allocations: https://ncc.gov.ng/technical-regulation/spectrum/frequency-allocations
