# MicroscaleLoRa

The node side of the Microscale LoRa link: a Forge board sends readings to a Microscale hub over
LoRa (868 MHz), encrypted and signed with its own key, and takes commands back in the moment
after it sends. The frame format, the keys and the radio settings are in
[docs/lora-link.md](../../../docs/lora-link.md).

- Works with any RadioLib LoRa radio: SX1262 (Ra-01SC) and SX1278 (Ra-01).
- Needs RadioLib 7 (built and measured on 7.7.1). RadioLib 8.0 changed `begin()` and dropped the
  packet-received callbacks, so this library does not build on it yet: in the Library Manager,
  pick 7.7.1 from RadioLib's version list.
- Needs a board with room for RadioLib: ESP32, RP2040, ATmega2560 and similar. An ATmega328
  (Uno, Nano) does not fit.
- Keeps Europe's 1 % duty cycle: `send()` returns `MSLORA_TOO_SOON` if called early, and
  `minIntervalMs()` says how long to wait or sleep.
- The frame counter is kept in flash (Preferences on ESP32, EEPROM on AVR). After a reset it
  starts at the next block, so the hub never refuses a new frame as a replay.

Examples:

- `Node`: an ESP32-C3 sending a temperature and a relay state, and switching the relay on command.
- `Modem`: the radio for the hub, on USB serial to `adapters/lora_bridge.py`.

`extras/host_test.cpp` builds the frame code on a PC for `tests/test_lora_arduino.py`, which
checks it against FIPS-197, RFC 4493 and the hub's own Python.
