# Matter bridge

Puts canonical `microscale-iot-core` devices into **Apple Home, Google Home, Alexa and
SmartThings**. One bridge, paired once, carrying every device configured on it.

```bash
npm install
cp config.example.yaml config.yaml     # edit it
npm start                              # prints a pairing code and a QR
```

## What this is for, and what it is not

Those ecosystems are **device-level** worlds. Matter can express a switch, a plug and an
electrical sensor. None of them has a slot for *"make the batteries last eight hours"* — there
is nothing to map that onto.

So **devices** come through here, and **goals** go to the HEM planner's own `/ask` endpoint
(see [`microscale-hem`](../../../microscale-hem), and its
[voice guide](../../../microscale-hem/docs/voice-and-ecosystems.md) for the Siri Shortcut).

## The one design decision

**A command from a controller is published as a HOLD, not as a device command.**

```json
{ "v": "off", "by": "matter:apple-home", "until": 1788660000000 }
```

A hold is the canonical way a person says *"leave this alone for a while"*: it outranks the
controller for as long as it lasts, and then lapses. So "Hey Siri, turn off the water heater"
becomes a first-class user override that the planner plans **around** and prices — not a
second control path fighting the first, and not an instruction that silently means *forever*.

The whole ecosystem question therefore needs **no new mechanism**, which is the strongest
evidence the override design was right.

Two consequences worth knowing:

- **State is never echoed optimistically.** A controller's command publishes a hold and stops
  there; the on/off attribute is updated when the load actually switches and says so on its
  canonical topic. A relay that failed to close is never reported to Apple Home as closed.
- **Matter has no idea which loads are protected.** The kernel will refuse to *shed* a
  never-shed load, but nothing stops a person switching one off from a phone. Do not expose a
  load you would not hand a guest a switch for.

## Configuration

One row per device. `state_topic` is the canonical `device.relay` point; the hold topic and
the endpoint's stable id are derived from it, so there is one thing to keep right rather than
three that can drift apart. See [`config.example.yaml`](config.example.yaml).

The endpoint id comes from the topic, not the label — so renaming a device in the config does
not make controllers see a brand-new accessory.

## Tests

```bash
npm test
```

18 tests over the translation layer — topic parsing, envelope reading, hold construction and
expiry, config validation (including refusing a topic from another site, which would expose
someone else's house through this bridge), and message routing.

The Matter protocol itself is a library call; everything that could actually be *wrong* lives
in [`src/bridge.js`](src/bridge.js), and that is what is covered.

## Verified by hand, and what is not

Run against a live broker, the service:

- starts, opens its storage, and creates an `Aggregator` with one bridged endpoint per device
  (`OnOffPlugInUnit` for an outlet, `OnOffLight` for a light);
- advertises over mDNS and prints a working manual pairing code and QR;
- subscribes to the canonical topics and applies incoming state to the Matter attribute.

**Not yet verified: commissioning from a real controller**, which needs an iPhone or a Google
Home on the same network. That is the next thing to do with this, and until it is done the
bridge should be treated as unproven against a real ecosystem.

## Known quirk: it produces no output when stdio is a pipe

Run in a terminal, or with stdout redirected to a file, the service logs normally. Spawned
with its stdio wired to a **pipe** it emits nothing at all — while running perfectly: it
connects, subscribes and serves. That matters because systemd and Docker both give a process
pipes.

Not yet root-caused, and not the bridge's own logging (a plain `console.log` before matter.js
starts comes through fine). Until it is understood, run it with output redirected to a file:

```bash
node src/index.js config.yaml >> /var/log/matter-bridge.log 2>&1
```

An end-to-end service test is deliberately absent rather than red: it could not observe the
child's output reliably, and a test that fails for reasons unrelated to the code is worse than
one that does not exist.

## Before this goes to a customer

`vendorId` is the Matter **test** vendor id (`0xfff1`). Fine for a house and for development;
a product needs a real one from the CSA, along with certification.
