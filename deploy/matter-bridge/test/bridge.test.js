/**
 * The translation layer, which is where anything can actually be wrong. The Matter protocol
 * plumbing is a library call; these are the decisions.
 */
import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  DEFAULT_HOLD_MINUTES, Device, RELEASE, envelopeValue, holdFor, holdTopic, loadConfig,
  parseTopic, powerTopicFor, relayToOnOff, route,
} from "../src/bridge.js";

const STATE = "ms/habeeb-lagos/din-03/main/device.relay";

describe("canonical topics", () => {
  it("derives everything else from the one topic a config row names", () => {
    assert.deepEqual(parseTopic(STATE), {
      site: "habeeb-lagos", device: "din-03", channel: "main", metric: "device.relay",
    });
    assert.equal(holdTopic(STATE), `${STATE}/hold`);
    assert.equal(powerTopicFor(STATE),
      "ms/habeeb-lagos/din-03/main/electrical.active_power");
  });

  it("refuses anything that is not a canonical point topic", () => {
    assert.throws(() => parseTopic("zigbee2mqtt/plug"), /not a canonical point topic/);
    assert.throws(() => parseTopic("ms/site/dev/chan"), /not a canonical point topic/);
  });
});

describe("reading canonical state", () => {
  it("unwraps an envelope, and tolerates a bare value", () => {
    assert.equal(envelopeValue('{"t":1,"v":"on"}'), "on");
    assert.equal(envelopeValue('"on"'), "on");
    assert.equal(envelopeValue("on"), "on");
    assert.equal(envelopeValue('{"t":1,"v":1450}'), 1450);
  });

  it("treats an empty or missing payload as nothing to say", () => {
    assert.equal(envelopeValue(""), null);
    assert.equal(envelopeValue(null), null);
  });

  it("says it does not know rather than guessing off", () => {
    // A device that has never reported must not appear in Apple Home as switched off — that
    // is a claim about the world, and we do not have it.
    assert.equal(relayToOnOff(undefined), null);
    assert.equal(relayToOnOff("maybe"), null);
    assert.equal(relayToOnOff("on"), true);
    assert.equal(relayToOnOff("off"), false);
  });
});

describe("a controller command becomes a hold", () => {
  it("names the fabric, so the audit trail can say who", () => {
    const hold = holdFor(true, { fabric: "apple-home", now: 1_000_000 });
    assert.equal(hold.v, "on");
    assert.equal(hold.by, "matter:apple-home");
  });

  it("expires, so 'turn the heater on' cannot mean 'forever'", () => {
    const hold = holdFor(true, { minutes: 120, now: 1_000_000 });
    assert.equal(hold.until, 1_000_000 + 120 * 60_000);
    assert.equal(DEFAULT_HOLD_MINUTES, 120);
  });

  it("can be made indefinite deliberately, not by accident", () => {
    assert.equal(holdFor(false, { minutes: 0 }).until, undefined);
  });

  it("has a way to release rather than only to grip", () => {
    assert.equal(RELEASE, null);
  });
});

describe("configuration", () => {
  const base = {
    site: "habeeb-lagos",
    devices: [
      { id: "heater", label: "Water heater", state_topic: STATE,
        power_topic: "ms/habeeb-lagos/din-03/main/electrical.active_power" },
      { id: "aircon", label: "Living room A/C", type: "light",
        state_topic: "ms/habeeb-lagos/din-05/main/device.relay" },
    ],
  };

  it("loads devices and subscribes to what each one needs", () => {
    const config = loadConfig(structuredClone(base));
    assert.equal(config.devices.length, 2);
    assert.deepEqual(config.devices[0].subscriptions,
      [STATE, "ms/habeeb-lagos/din-03/main/electrical.active_power"]);
    assert.deepEqual(config.devices[1].subscriptions,
      ["ms/habeeb-lagos/din-05/main/device.relay"]);
  });

  it("gives each endpoint an id derived from its topic, so a rename is not a new device", () => {
    const config = loadConfig(structuredClone(base));
    assert.equal(config.devices[0].uniqueId, "habeeb-lagos.din-03.main");

    const renamed = structuredClone(base);
    renamed.devices[0].label = "Geyser";
    assert.equal(loadConfig(renamed).devices[0].uniqueId, "habeeb-lagos.din-03.main");
  });

  it("refuses a topic from another site", () => {
    // Otherwise this bridge would quietly expose someone else's house.
    const other = structuredClone(base);
    other.devices[0].state_topic = "ms/other-site/din-03/main/device.relay";
    assert.throws(() => loadConfig(other), /different site/);
  });

  it("refuses duplicates, unknown types and an empty bridge", () => {
    const dupe = structuredClone(base);
    dupe.devices[1].id = "heater";
    assert.throws(() => loadConfig(dupe), /duplicate device id/);

    const wrongType = structuredClone(base);
    wrongType.devices[0].type = "kettle";
    assert.throws(() => loadConfig(wrongType), /type must be outlet or light/);

    assert.throws(() => loadConfig({ site: "s", devices: [] }), /nothing on it/);
    assert.throws(() => loadConfig({ devices: [] }), /missing `site`/);
  });

  it("refuses a device with no topic rather than exposing a dead endpoint", () => {
    assert.throws(() => new Device({ id: "x" }, 0), /missing state_topic/);
  });
});

describe("routing what arrives", () => {
  const devices = loadConfig({
    site: "habeeb-lagos",
    devices: [{ id: "heater", state_topic: STATE,
                power_topic: "ms/habeeb-lagos/din-03/main/electrical.active_power" }],
  }).devices;

  it("reports a state change once, and stays quiet when nothing changed", () => {
    assert.deepEqual(route(devices, STATE, '{"v":"on"}'),
      { device: devices[0], change: "on", value: true });
    assert.equal(route(devices, STATE, '{"v":"on"}'), null);   // same again: nothing to do
    assert.equal(route(devices, STATE, '{"v":"off"}').value, false);
  });

  it("tracks measured power", () => {
    assert.equal(route(devices, "ms/habeeb-lagos/din-03/main/electrical.active_power",
      '{"v":2950}').value, 2950);
  });

  it("ignores topics no device asked for", () => {
    assert.equal(route(devices, "ms/habeeb-lagos/other/main/device.relay", '{"v":"on"}'), null);
  });

  it("ignores a reading it cannot understand rather than inventing a state", () => {
    devices[0].on = true;
    assert.equal(route(devices, STATE, "garbage"), null);
    assert.equal(devices[0].on, true);       // unchanged
  });
});
