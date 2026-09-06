/**
 * Microscale Matter bridge — canonical MQTT devices in Apple Home, Google Home and Alexa.
 *
 *     node src/index.js config.yaml
 *
 * Pair it once from any of those apps; a single bridge carries every device on it.
 *
 * WHAT THIS IS FOR. Apple Home and Google Home are device-level worlds. They can express
 * "turn off the water heater" and have no slot at all for "make the batteries last eight
 * hours". So devices come through here, and goals go to the HEM planner's own endpoint.
 *
 * A command from a controller is published as a HOLD, never as a device command — see
 * bridge.js. That makes a Siri instruction a first-class user override the planner plans
 * around and prices, rather than a second control path fighting the first.
 */
import { readFileSync } from "node:fs";
import { Endpoint, Environment, ServerNode, VendorId } from "@matter/main";
import { BridgedDeviceBasicInformationServer, OnOffServer } from "@matter/main/behaviors";
import { AggregatorEndpoint } from "@matter/main/endpoints";
import { OnOffLightDevice, OnOffPlugInUnitDevice } from "@matter/main/devices";
import mqtt from "mqtt";
import { parse as parseYaml } from "yaml";

import { RELEASE, holdFor, loadConfig, route } from "./bridge.js";

/**
 * Log to STDERR, not stdout.
 *
 * Node's stdout is asynchronous when it is a pipe, and matter.js keeps the event loop busy
 * enough at startup that the buffer is never flushed — so under systemd or Docker, where
 * stdout IS a pipe, this service printed nothing at all while running perfectly. It looked
 * dead. stderr is synchronous for pipes and files, and service logs belong there anyway.
 */
const log = (...args) => console.error(...args);

const configPath = process.argv[2] ?? "config.yaml";
const config = loadConfig(parseYaml(readFileSync(configPath, "utf8")));

// ── MQTT ─────────────────────────────────────────────────────────────────────
const url = config.broker.url ?? `mqtt://${config.broker.host}:${config.broker.port ?? 1883}`;
const client = mqtt.connect(url, {
  username: config.broker.username,
  password: config.broker.password,
  clientId: `${config.site}.matter-bridge`,
});

/** Publish a hold. The ONLY thing this bridge ever writes. */
function publishHold(device, hold) {
  client.publish(
    device.holdTopic,
    hold === RELEASE ? "" : JSON.stringify(hold),
    { qos: 1, retain: true },
  );
}

// ── Matter ───────────────────────────────────────────────────────────────────
// Commissioning state lives here. Lose it and every controller has to re-pair, so it is a
// configured path rather than a default under the running user's home directory.
const environment = Environment.default;
environment.vars.set("storage.path", config.bridge.storage);

const server = await ServerNode.create({
  id: `${config.site}-bridge`,
  network: { port: config.bridge.port },
  commissioning: {
    passcode: config.bridge.passcode,
    discriminator: config.bridge.discriminator,
  },
  productDescription: { name: config.bridge.name, deviceType: AggregatorEndpoint.deviceType },
  basicInformation: {
    vendorName: "Microscale",
    vendorId: VendorId(0xfff1), // the test vendor id — replace before shipping to customers
    productName: "Microscale Energy Bridge",
    productLabel: config.bridge.name,
    nodeLabel: config.bridge.name,
    uniqueId: `microscale-${config.site}`,
  },
});

const aggregator = new Endpoint(AggregatorEndpoint, { id: "loads" });
await server.add(aggregator);

const endpoints = new Map();

for (const device of config.devices) {
  const base = device.type === "light" ? OnOffLightDevice : OnOffPlugInUnitDevice;

  // A bridged endpoint that turns its own on/off command into a hold. Everything a
  // controller can ask for arrives here, and leaves as an override with an expiry.
  const Behaviour = class extends OnOffServer {
    async on() {
      log(`  ${device.label}: asked ON from a controller -> hold`);
      publishHold(device, holdFor(true, { minutes: device.holdMinutes }));
      // Deliberately NOT setting the attribute here. The confirmed state comes back on the
      // canonical topic when the load actually switches, so a relay that failed to close is
      // never reported to Apple Home as closed.
    }
    async off() {
      log(`  ${device.label}: asked OFF from a controller -> hold`);
      publishHold(device, holdFor(false, { minutes: device.holdMinutes }));
    }
  };

  const endpoint = new Endpoint(
    base.with(Behaviour, BridgedDeviceBasicInformationServer),
    {
      id: device.uniqueId.replace(/[^A-Za-z0-9]/g, "_"),
      bridgedDeviceBasicInformation: {
        nodeLabel: device.label,
        productName: device.label,
        productLabel: device.label,
        uniqueId: device.uniqueId,
        vendorName: "Microscale",
        reachable: true,
      },
    },
  );
  await aggregator.add(endpoint);
  endpoints.set(device.id, endpoint);
}

// ── the two directions ───────────────────────────────────────────────────────
client.on("connect", () => {
  const topics = config.devices.flatMap((d) => d.subscriptions);
  client.subscribe(topics, { qos: 1 });
  log(`matter bridge: ${config.devices.length} devices on ${config.site} via ${url}`);
});

client.on("message", (topic, payload) => {
  const changed = route(config.devices, topic, payload.toString());
  if (!changed || changed.change !== "on") return;
  log(`  ${changed.device.label}: ${changed.value ? "on" : "off"}`);
  // Reflect the CONFIRMED state, which is what makes Apple Home agree with the breaker.
  // A rejection here must be LOUD: an unhandled one in an MQTT handler is how a bridge ends
  // up connected, subscribed, and quietly not updating anything.
  endpoints.get(changed.device.id)
    ?.set({ onOff: { onOff: changed.value } })
    .catch((error) => log(`  ${changed.device.label}: could not update — ${error}`));
});

try {
  await server.start();
} catch (error) {
  // Two bridges on one host is a real deployment, so say what to do rather than printing a
  // stack trace about a UDP socket.
  if (String(error).includes("address-in-use")) {
    log(`Port ${config.bridge.port} is already in use — another bridge is running. `
      + "Give this one its own `bridge.port` and `bridge.discriminator`.");
    process.exit(1);
  }
  throw error;
}

const pairing = server.state.commissioning.pairingCodes;
if (!server.lifecycle.isCommissioned) {
  log("\nPair this bridge from Apple Home, Google Home or Alexa:");
  log(`  code: ${pairing.manualPairingCode}`);
  log(`  or scan: ${pairing.qrPairingCode}\n`);
} else {
  log("already paired\n");
}

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, async () => {
    client.end();
    await server.close();
    process.exit(0);
  });
}
