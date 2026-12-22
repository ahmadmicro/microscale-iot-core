# LoRaWAN on the hub

*21 Dec 2026, radios step 8 (docs/radios.md §5b). Software built and tested against simulated
ChirpStack events; **no gateway or LoRaWAN sensor has been run yet**. See "What is checked".*

LoRaWAN is for **shop-bought** long-range sensors: tank gauges, soil probes, door contacts, GPS
trackers, relays. Forge boards use our own LoRa link instead (docs/lora-link.md). One gateway on
the hub hears every sensor within a few kilometres; each sensor becomes a device of the site, like
a Zigbee sensor.

```
sensor ))) SX1302 gateway → lora_pkt_fwd → ChirpStack Gateway Bridge → ChirpStack → chirpstack_bridge → ms/<site>/lw-xxxxxx/...
           (on the hub)     (Semtech UDP)   (MQTT eu868/gateway/...)    (MQTT application/...)
```

**ChirpStack** (v4, MIT) is the LoRaWAN network server: it keeps each sensor's keys, lets it join,
drops the copies of a message heard by two gateways, decrypts it, and decodes it with the codec on
the sensor's **device profile** (the maker's published decoder). `adapters/chirpstack_bridge.py`
turns ChirpStack's decoded events into canonical topics through a table,
`schema/lorawan-profiles.yaml`.

## What to buy

Only **EU868** parts: Nigeria uses Europe's bands (docs/radios.md §5). US915, AS923 and EU868
versions of the same gateway or sensor look identical; only EU868 works here. Check the label.

**Gateway: an SX1302/SX1303 "CoreCell" concentrator, EU868**, one of:

| Part | Connects | Setup finds it? |
|---|---|---|
| RAK2287 or RAK5146 **SPI** on RAK's Pi HAT | SPI on the Pi header | no: declare `concentrator: spi` |
| Seeed WM1302 **SPI** (with its Pi HAT) | SPI | no: declare `concentrator: spi` |
| RAK5146 / RAK2287 **USB**, Seeed WM1302 **USB** | USB (an STM32 shows as an ST Virtual COM Port, 0483:5740) | the port, once `concentrator: usb` is declared |

Plus an 868 MHz antenna on the concentrator's u.FL/SMA (never power it up without one), mounted
high and outside for range. A ready-made gateway (RAK7268, Dragino LPS8) also works: point its
packet forwarder at the hub's address, UDP 1700, with `lora-pkt-fwd` left off. That path is not
set up by `hubctl` yet.

**Sensors: EU868, LoRaWAN 1.0.x, OTAA.** The table covers these families:

| Family | Rows (vendor.model) | Canonical metrics |
|---|---|---|
| Temperature / humidity | `dragino.lht65n`, `milesight.em300-th` | environment.temperature, environment.humidity, device.battery |
| Water / tank level | `dragino.ldds75`, `milesight.em500-udl` | level.distance (m), level.fraction (with the tank's sizes) |
| Soil | `dragino.lse01`, `milesight.em500-smtc` | soil.moisture (%), soil.temperature, soil.conductivity (µS/cm) |
| Door / contact | `dragino.lds02`, `milesight.ws301` | environment.contact |
| GPS tracker | `dragino.lgt92`, `milesight.at101` | position.latitude, position.longitude |
| Relay (writable) | `dragino.lt22222-l` (2 relays: channels ro1, ro2), `milesight.ws52x` (socket) | device.relay, electrical.* (WS52x) |

Every device also reports `device.rssi` and `device.snr` (the best gateway that heard it) and
`device.battery` from ChirpStack's status events, when the sensor answers them. Battery
**volts** from a decoder are not turned into a percentage (the curve depends on the cell).

`python adapters/chirpstack_bridge.py <config> profiles` lists the rows. A sensor not in the table
still works: it reports its signal and battery, and the bridge logs its fields once, so a row can
be written for it. That is rule 5 of docs/radios.md: translate what others make, one row a family.

## A partner adds a gateway

1. Fit the concentrator (HAT on the Pi header, or USB), with its antenna.
2. In `config/hub.yaml`:

   ```yaml
   lorawan:
     concentrator: spi        # or usb
     reset_gpio: 17           # spi: RAK and Seeed HATs use 17
     chirpstack: hub          # ChirpStack on this hub (the default)
   ```

3. `./hubctl setup`. It writes `config/run/chirpstack_bridge.yaml` and ChirpStack's secrets
   (`config/secrets/lorawan.env`, mode 600, never printed), and turns on the `lorawan` compose
   profile. That profile runs the packet forwarder, the gateway bridge, ChirpStack with its
   Postgres and Redis, ChirpStack's REST API and the ChirpStack bridge. The first
   `docker compose build` fetches and builds Semtech's sx1302_hal (V2.1.0). The packet forwarder
   reads the gateway's EUI from the chip; `gateway_eui:` in hub.yaml overrides it.
4. Once only, make the API key the bridge's `add-device` uses, and keep it on the hub:

   ```sh
   docker compose run --rm chirpstack -c /etc/chirpstack create-api-key --name hub
   # put the token it prints in config/secrets/chirpstack.token (chmod 600)
   ```

5. Device profiles: in ChirpStack's web UI (on the hub, port 8080 on loopback: reach it with an
   SSH tunnel) make one device profile per sensor model, **region EU868, LoRaWAN 1.0.3, OTAA**, with
   the maker's codec (ChirpStack can import the LoRaWAN device repository's profiles and codecs).
   Name it after the model ("Dragino LHT65N"): the name is how the bridge finds the table row.

### ChirpStack on our VM instead

For small sites with a good internet link, one ChirpStack on our VM serves every customer, and the
hub runs only the gateway side:

```yaml
lorawan:
  concentrator: spi
  chirpstack: cloud
  cloud: { gateway_mqtt: wss://<cloud broker>/mqtt, mqtt: wss://<cloud broker>/mqtt,
           username: <site>, application: <the site's ChirpStack application id> }
```

with the site's broker password in `config/secrets/chirpstack-cloud.pw`. Setup then turns on
`lorawan-cloud` (packet forwarder, gateway bridge pointed at the cloud, and the ChirpStack bridge
reading the site's application there). The hub's own Postgres and Redis are not run. On the
cloud side: `allow_unknown_gateways=false`, each gateway added with `add-gateway`, one tenant or
application per site, and the broker's ACL keeping each site to its own topics. **Configured, not
deployed:** there is no ChirpStack on the VM yet, and with the internet down a cloud-ChirpStack
site loses its LoRaWAN readings (they are not queued), which is why ChirpStack on the hub is the
default where the internet is unreliable.

**Why it cannot be deployed as configured (22 Dec 2026).** The broker's ACL (a JWT per hub or
device, `historian/provision.py` `hub_acl`) allows a site's credentials only `ms/<site>/…`.
ChirpStack's gateway topics are `<region prefix>/gateway/<EUI>/event|command/…` and its
integration events `application/<id>/…`, none under a site, so a hub's gateway bridge and its
ChirpStack bridge are refused. A wildcard prefix does not help: ChirpStack publishes downlinks
(the OTAA join-accept among them) to its literal prefix. What it needs, before anything goes on
the VM: (1) the hub's gateway bridge publishing under `ms/<site>/<hub>/lwgw/…` (its topic
templates are configurable); (2) on the cloud side, a ChirpStack-side relay (or EMQX topic
rewrite) mapping each gateway EUI to its site both ways, with gateways registered per site
through the provisioning API; (3) the site's application events relayed into `ms/<site>/…` by the
cloud, not read by the hub from ChirpStack's own topics. That is new broker routing on the
production broker every customer uses, so it waits for a decision and the bench check of the
on-hub ChirpStack.

## A partner adds a sensor

1. From the sensor's label or sheet: **DevEUI**, **JoinEUI** (AppEUI on older labels) and the
   **AppKey**. A TR005 QR code (`LW:D0:<JoinEUI>:<DevEUI>:...`) has the two EUIs; the AppKey is
   on the maker's sheet.
2. On the hub:

   ```sh
   docker compose exec chirpstack-bridge python adapters/chirpstack_bridge.py \
       /config/run/chirpstack_bridge.yaml add-device \
       --label "LW:D0:A840410000000101:A840414EC1B2C3D4:..." --profile dragino.lht65n --name "Cold room"
   # AppKey (32 hex digits, not shown):
   ```

   The AppKey is typed at the prompt, or read from `--app-key-file` (`-` for stdin) or
   `LORAWAN_APP_KEY`. It is never taken on the command line (shell history, `ps`), never printed,
   never logged and never in an error message. It goes to ChirpStack only (the 1.0.x AppKey is
   stored as ChirpStack's `nwkKey`). The bridge creates the application `microscale` the first time,
   finds the device profile by name, and tags the device with its table row
   (`microscale_profile`).
3. Power the sensor on (most need a button press or the magnet). It joins; the bridge registers it
   as `lw-<last 6 hex of the DevEUI>` and its readings appear. A sensor's first uplink also
   registers it, if the join was missed.
4. Name it, set a tank's sizes, or pin its row, under `lorawan.devices` in `hub.yaml` (by
   DevEUI), then `./hubctl setup`:

   ```yaml
   lorawan:
     devices:
       a8404100001f7e51: { profile: dragino.ldds75, name: Roof tank, tank: { empty_m: 2.5, full_m: 0.5 } }
   ```

   `empty_m` and `full_m` are the gauge's distance to the surface when the tank is empty and full;
   with them the tank's `level.fraction` (0-1) is published beside `level.distance`.

## How the bridge behaves

- **Ids:** `lw-` + the last 6 hex digits of the DevEUI, the provisioning API's own rule
  (`iotcore.hub.child_id("lorawan", …)`; the radio `lorawan` is new in both copies of `RADIOS`).
  Registered through the hub's local API, so a sensor added with the internet down is a child at
  once and reaches the cloud later. Descriptor: `via` the hub, `radio: lorawan`, `address` the DevEUI.
- **Readings** carry the uplink's own time. An uplink seen before the sensor is registered is held
  (the latest one) and published once it is.
- **Duplicates** are dropped: the same deduplication id, or a frame counter already passed without
  a newer time. A join resets the counter; a counter that goes back with a newer time is taken
  (the sensor rejoined unseen). Counters are kept across restarts in `state_file`.
- **Commands** only for points the row declares writable: the bytes and fPort from the row go to
  ChirpStack's queue (`application/<app>/device/<DevEUI>/command/down`). The ack comes when the
  device's next uplink reports the new state, or `unreachable` after `command_timeout_s` (30 min by
  default: a class A device hears its downlink only after it sends). Anything else: `not_writable`
  or `out_of_range` at once.
- **Unknown fields** are logged once per device, never guessed at. A device with no row logs all
  its fields once, and so does a device whose profile has no codec.

## What is checked

Tested (`tests/test_chirpstack_bridge.py`, 19 tests, against the real provisioning API on Postgres
and a live mosquitto): every table row maps to canonical metrics, a value for each family, profile
names picking rows, unknown fields reported once, a device with no row, a join registering the
child, uplinks published with their own time, fCnt and deduplication-id dedupe, a rejoin, counters
saved mode 600, an uplink held until registration, the tank fraction, battery from status events,
signal from the best gateway, malformed and out-of-range events ignored, the relay downlink's bytes
and fPort and its ack, refused commands, the timeout. Adding a device: TR005 labels, the REST
calls (against a fake), and that the AppKey is never printed or put in an error. Hub setup: the
concentrator declared or found by USB id and kept away from the other probes, the configs, the
secrets file (mode 600), the `lorawan` and `lorawan-cloud` profiles, and the EU868 channel plan.
`docker compose config` accepts the profiles.

**Not checked:**
- **No gateway and no LoRaWAN sensor has been run.** The ChirpStack events in the tests are
  written from ChirpStack v4's documented JSON schema, not captured from a live server.
- The table's field names are the makers' published decoders as we know them, and the relay
  downlink bytes (LT-22222-L `03 aa bb` on fPort 2, WS52x `08 01/00 FF` on fPort 85) are from the
  makers' manuals. The first of each family on the bench confirms or corrects its row.
- No image has been pulled or built here (no Docker daemon used): ChirpStack 4.20.2, its gateway
  bridge 4.1.2 and REST API 4.20.2, Postgres 16.16, Redis 7.4.12 (all pinned in
  deploy/hub/docker-compose.yml), and the sx1302_hal build. ChirpStack's config keys,
  the `create-api-key` command and `allow_unknown_gateways` are as ChirpStack v4 documents them;
  the SX1302 config follows the HAL's EU868 reference, and its TX gain table should be checked
  against the HAL's file for the module used.
- The HAT reset through `gpioset` (gpiochip0) is unchecked on a Pi 5. The USB detection by id
  (0483:5740) is unchecked on a real CoreCell USB.
- ChirpStack on the VM (`lorawan-cloud`) is configured, not deployed.

The bench check (radios step 8): a Pi with an SX1302 HAT, ChirpStack on the hub, and one EU868
sensor (an LHT65N or LDDS75) added with `add-device`, reading on canonical topics end to end; then
a relay (LT-22222-L) switched from the dashboard and acked.
