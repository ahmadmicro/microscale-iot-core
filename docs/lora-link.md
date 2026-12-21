# Microscale LoRa link

The point-to-hub LoRa link for Forge boards (docs/radios.md §5a, step 6 of §8). Nodes send short,
encrypted, signed frames; the hub checks them with each node's key and publishes canonical
readings; commands go back in the node's receive window after it sends.

| Part | Where |
|---|---|
| Frames, keys, airtime, duty cycle (hub) | `sdk/iotcore/lora.py` |
| Bridge on the hub (hub key, MQTT, commands) | `adapters/lora_bridge.py` |
| Node library (Arduino, any RadioLib LoRa radio) | `firmware/arduino/MicroscaleLoRa` |
| The hub's modem (ESP32 + SX1262 on USB serial) | `firmware/arduino/MicroscaleLoRa/examples/Modem` |
| Metric ids (frozen) | `schema/canonical/lora-ids.yaml` → `src/ms_lora_ids.h` (generated) |
| Tests | `tests/test_lora_link.py`, `test_lora_bridge.py`, `test_lora_arduino.py` |

## Frame

All integers are little-endian.

```
| 0x10 | type (1) | node id (4) | seq (4) | encrypted: flags (1) + readings | MIC (4) |
reading = metric id (1) | channel (1) | value, float32 (4)
```

- **type** 0 = uplink (node → hub), 1 = downlink (hub → node). The high nibble is the version (1).
- **flags**: uplink bit 0 = the node listens for a downlink after this frame. Downlink bit 0 =
  more commands are waiting.
- **readings**: at most 6, so a frame stays within 51 bytes. A downlink carries commands in the
  same form: the value the point should take.
- **Values**: numbers as float32. An enum goes as its index in the registry's list
  (`device.relay`: 0 = off, 1 = on), a bool as 0/1. Text metrics don't go over LoRa.
- **Channels** are indexes into the node's channel list. The hub keeps the names (from
  `add-node --channels main,dht22,relay_1`), so a Forge board's channels match its parts, as on
  Zigbee.

## Keys and crypto

Each node has a 16-byte root key, made on the hub by `add-node` and pasted into the sketch. It
never leaves the hub's nodes file (mode 600) or the node, and it is not sent to the cloud.

- Two keys are derived from it: `enc = AES(root, 01 00…)` and `mic = AES(root, 02 00…)`.
- **Encryption** is AES-128 CTR with LoRaWAN's counter blocks:
  `01 | 0000 0000 | dir | node id | seq | 00 | i`.
- **MIC** is the first 4 bytes of AES-CMAC (RFC 4493) over
  `B0 = 49 | 0000 0000 | dir | node id | seq | 00 | len`, then header + ciphertext.
- **Replays**: the hub accepts only a seq above the last one it took from that node, and keeps
  its counters on disk (`state_file`). The node keeps its counter in flash and claims it 64
  frames at a time (one flash write per 64 frames). After a reset it starts at the next block, so
  its counter never goes backwards. Downlinks have their own counter, which the node also stores.

## Radio

EU868, the band for everything we make (docs/radios.md, "Frequency: Europe's rules").

| | Frequency | Settings | Duty cycle |
|---|---|---|---|
| Uplinks | 868.1 MHz (g1) | SF9, 125 kHz, CR 4/5, sync word 0x12, 14 dBm | 1 % |
| Downlinks | 869.525 MHz (g3, LoRaWAN's RX2) | SF9, 125 kHz, 14 dBm | 10 % |
| 433 MHz option, both ways | 433.175 up, 434.665 down | SF9, 125 kHz, **10 dBm** | 10 % |

A hub listens on one band. The 433 MHz option is for the Ra-01 (SX1278), the only link radio in
stock on 20 Dec 2026 (the Ra-01SC showed 0 in stock). It is set with `radio.band: 433` on the
hub and `#define MSLORA_BAND 433` in the node's sketch.

- **Receive window**: the node listens on the downlink frequency from 950 ms after its uplink
  ends until its longest possible downlink would have ended. The hub's modem sends exactly
  1.000 s after the uplink ended, timed on the modem's own clock.
- **Duty cycle**: both sides apply the off-time rule LoRaWAN stacks use. After sending for T
  seconds, that sub-band stays quiet for T × (1/d − 1). A node sending 6 readings at SF9
  (≈ 250 ms on air) may send about once every 25 s. `minIntervalMs()` gives the exact figure.
  The hub's downlinks share one 10 % budget across all its nodes. When the band is busy, a
  node's commands wait for its next frame.
- **Commands**: the newest command for a point replaces an older one still waiting.
  - A command is acked `ok` when the node next reports the commanded value.
  - It is acked `unreachable` after 3 downlinks with no such report.
  - A command the node can't take is refused at once: an unknown channel or a metric that isn't
    writable gets `not_writable`, and a bad value gets `out_of_range`.

## Hardware

- **Hub**: an ESP32 + Ra-01SC (SX1262, 868 MHz) running the Modem example, on USB to the hub
  computer. The modem knows no keys; the bridge does everything else.
- **Nodes**: any board with room for RadioLib.
  - Measured with RadioLib 7.7.1: an ESP32-C3 node uses 24 % of flash, and an ATmega2560 (Mega)
    uses 16 %. The library builds on RadioLib 8 too (0.2.0, 21 Dec 2026): the Node example on an
    ESP32-C3 is 22 % on both 7.7.1 and 8.0.0. RadioLib 8 takes Hz, not MHz, so radio calls go
    through `src/ms_lora_radio.h`.
  - An ATmega328 (Uno, Nano) does not fit: RadioLib's SX1262 driver alone is 109 % of its flash
    (SX1278: 106 %). Forge must not offer LoRa on those boards.
- **433 MHz parts** (Ra-01, SX1278) use the same library with `MSLORA_BAND 433`, which holds them
  to 10 dBm (10 mW e.r.p.). New designs use the Ra-01SC on 868 MHz.

## Adding a node

```
python adapters/lora_bridge.py lora_bridge.yaml add-node --model forge-weather --channels main,dht22,relay_1
#define MS_LORA_NODE_ID 0x1a2b3c4dUL
#define MS_LORA_KEY { 0x.., ... }
// channels: 0 = main, 1 = dht22, 2 = relay_1
// device id on the hub: lora-2b3c4d
```

The bridge registers the node as a child of the hub (radio `lora`, address `0x1a2b3c4d`) and
publishes it once the hub's token covers it. A name set from the dashboard is kept in the nodes
file and the API, as for Zigbee.

## Not done yet

- **Bench check**: two Ra-01SC boards (a node and the modem), including the receive-window timing
  on real radios.
- **Forge**: `create_firmware_sketch` with `radio: lora`, and the hub and node reference designs.
- **Hub status**: the LoRa bridge publishes no hub `$meta`/`$online` of its own. That belongs to
  the hub image (step 1b).
