# MicroscaleIoT (Arduino, ESP32)

Puts an ESP32 product on Microscale IoT core with the same contract as the MicroPython SDK
([`../../micropython/iotcore.py`](../../micropython/iotcore.py)) and the checklist in
[docs/firmware-esp32.md](../../../docs/firmware-esp32.md).

| | |
|---|---|
| Boards | ESP32, ESP32-S3, ESP32-C3 (Arduino-ESP32 core 3.x). Not ESP8266, not Pico W. |
| Needs | ArduinoJson 7 (Library Manager). MQTT and HTTPS come from the ESP32 core itself. |
| Connects to | `wss://iot.microscale.net/mqtt` on port 443, checked against the core's root-certificate bundle. |
| Credential | one **device key** (`msk_…`), issued per device; see [docs/device-keys.md](../../../docs/device-keys.md). |
| Flash | about 1.1 MB with Wi-Fi + TLS. With WiFiManager as well, choose **Tools → Partition Scheme → Minimal SPIFFS (1.9MB APP with OTA)**: the default 1.2 MB app partition is 95 % full. |

## How it connects

1. `begin()` reads the device key from flash (or takes one as an argument).
2. When Wi-Fi is up, `tick()` posts the key to `https://<server>/api/token` on a background task
   and gets back a broker token (24 h by default), the site and the device id. The device
   never needs to be told its site or id: the key carries them.
3. MQTT over WebSocket with that token as the password, `$online false` as the Last-Will.
   On connect: retained `$meta`, retained `$online true`, `/cmd` subscriptions, then the
   buffered readings.
4. About 10 minutes before the token expires, a new one is fetched and the session is
   reopened with a clean disconnect (no `$online false` blip).
5. A refused key (`401`) puts the device in `KEY_REJECTED` and retries every 10 minutes. It
   keeps working locally the whole time; nothing in the library waits on the network.

## Contract details

- Readings are retained, QoS 1, `{t, v, u, q?, src?, seq, cid?}`. `t` is real epoch ms from
  NTP; readings taken before the clock is set are held and back-dated from uptime, never sent
  as 1970. The library starts SNTP itself unless the sketch already did, and keeps the
  sketch's `TZ`.
- `publish()` refuses a metric that is not in the registry, not declared with `point()`, or
  of the wrong type (number / true-false / text, enum values checked). It logs once to Serial.
- Offline: a RAM buffer (200 readings by default, `setBufferSize()`) replayed oldest first
  as `q:"stale"`. When it is full the oldest is dropped and counted in `dropped()`.
- Commands: bare values (v1.0) and `{v, id, …}` (v1.1). The handler runs on the loop task
  and returns the state the hardware reached; that state is published (with `cid` when the
  command had an `id`) and acknowledged on `<point>/ack`. Out-of-range requests are refused
  without calling the handler. `ttl`/`exp` fail-safes are not implemented yet.

## Status for a display or LED

`state()` / `stateText()`: `NO_KEY`, `WAITING_FOR_WIFI`, `GETTING_TOKEN`, `CONNECTING`,
`ONLINE`, `RETRYING`, `KEY_REJECTED`.

## Tests

`tests/test_arduino_sdk.py` compiles the transport-free core (`src/iotcore_model.*`) for
the PC and validates every envelope, descriptor and ack it produces against the canonical
schemas. Set `ARDUINO_CLI` to also compile both examples for ESP32, S3 and C3.
`src/iotcore_registry.h` is generated: `python tools/gen_fw_registry.py`.
