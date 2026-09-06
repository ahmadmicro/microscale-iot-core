/**
 * The translation layer: canonical MQTT <-> Matter.
 *
 * Kept free of both matter.js and mqtt so it can be tested in milliseconds. The protocol
 * plumbing in index.js is thin on purpose; everything that could be WRONG lives here.
 *
 * The one design decision that matters:
 *
 *   A command arriving from Apple Home, Google Home or Alexa is published as a HOLD, not as a
 *   device command.
 *
 * A hold is the canonical way a person says "leave this alone for a while": it outranks the
 * controller for as long as it lasts and then lapses. So a Siri command becomes a first-class
 * user override that the planner plans AROUND and prices, rather than a second control path
 * fighting the first. The whole ecosystem question needs no new mechanism — which is the
 * strongest evidence the override design was right.
 */

/** Default life of a hold created from a voice or app command, in minutes. */
export const DEFAULT_HOLD_MINUTES = 120;

/**
 * A canonical point topic is `ms/<site>/<device>/<channel>/<metric>`. Everything else the
 * bridge needs is derived from it, so a config row names one topic rather than five things
 * that can drift apart.
 */
export function parseTopic(topic) {
  const parts = String(topic).split("/");
  if (parts.length !== 5 || parts[0] !== "ms") {
    throw new Error(`not a canonical point topic: ${topic}`);
  }
  const [, site, device, channel, metric] = parts;
  return { site, device, channel, metric };
}

export function holdTopic(stateTopic) {
  return `${stateTopic}/hold`;
}

export function powerTopicFor(stateTopic) {
  const { site, device, channel } = parseTopic(stateTopic);
  return `ms/${site}/${device}/${channel}/electrical.active_power`;
}

/** Read a canonical envelope. Values may also arrive bare, which older publishers still do. */
export function envelopeValue(payload) {
  if (payload === null || payload === undefined) return null;
  let parsed = payload;
  if (typeof payload === "string") {
    const text = payload.trim();
    if (text === "") return null;
    try {
      parsed = JSON.parse(text);
    } catch {
      return text;
    }
  }
  return parsed !== null && typeof parsed === "object" && "v" in parsed ? parsed.v : parsed;
}

/** `device.relay` is the enum "on"/"off"; Matter wants a boolean. */
export function relayToOnOff(value) {
  if (value === "on" || value === true || value === 1) return true;
  if (value === "off" || value === false || value === 0) return false;
  return null; // never reported, or something we do not understand — say so, do not guess
}

/**
 * Build the hold a Matter command becomes.
 *
 * `by` names the fabric so the audit trail can answer "who turned this off?" with something
 * truer than "a computer". `until` is what stops "turn the heater on" from meaning "keep the
 * heater on forever" — a controller that goes away releases its grip on its own.
 */
export function holdFor(on, { fabric = "matter", minutes = DEFAULT_HOLD_MINUTES,
                              now = Date.now() } = {}) {
  const hold = { v: on ? "on" : "off", by: `matter:${fabric}` };
  if (minutes > 0) hold.until = now + minutes * 60_000;
  return hold;
}

/** Clearing a hold is a retained empty payload — the same way any retained topic is cleared. */
export const RELEASE = null;

export class Device {
  constructor(row, index) {
    if (!row || !row.state_topic) {
      throw new Error(`device ${row?.id ?? index}: missing state_topic`);
    }
    const { site, device } = parseTopic(row.state_topic);
    this.id = row.id ?? device;
    this.label = row.label ?? this.id;
    this.site = site;
    this.stateTopic = row.state_topic;
    this.holdTopic = holdTopic(row.state_topic);
    this.powerTopic = row.power_topic ?? null;
    this.type = row.type ?? "outlet"; // outlet | light
    if (!["outlet", "light"].includes(this.type)) {
      throw new Error(`${this.id}: type must be outlet or light, got ${row.type}`);
    }
    this.holdMinutes = row.hold_minutes ?? DEFAULT_HOLD_MINUTES;
    // Matter needs a stable unique id per bridged endpoint; deriving it from the topic means
    // it survives a rename in the config and a controller does not see a brand-new device.
    this.uniqueId = `${site}.${device}.${parseTopic(row.state_topic).channel}`;
    this.on = null;
    this.powerW = null;
  }

  /** Topics this device wants to hear about. */
  get subscriptions() {
    return [this.stateTopic, ...(this.powerTopic ? [this.powerTopic] : [])];
  }
}

export function loadConfig(doc) {
  if (!doc || !doc.site) throw new Error("config: missing `site`");
  const rows = doc.devices ?? [];
  if (!Array.isArray(rows) || rows.length === 0) {
    throw new Error("config: no devices to expose — a bridge with nothing on it is a bug");
  }
  const devices = rows.map((row, i) => new Device(row, i));

  const wrongSite = devices.filter((d) => d.site !== doc.site);
  if (wrongSite.length) {
    // A topic from another site would expose someone else's house through this bridge.
    throw new Error(
      `config: ${wrongSite.map((d) => d.id).join(", ")} name a different site than ${doc.site}`,
    );
  }
  const seen = new Set();
  for (const d of devices) {
    if (seen.has(d.id)) throw new Error(`config: duplicate device id ${d.id}`);
    seen.add(d.id);
  }

  return {
    site: doc.site,
    broker: doc.broker ?? { host: "localhost", port: 1883 },
    bridge: {
      name: doc.bridge?.name ?? `Microscale ${doc.site}`,
      port: doc.bridge?.port ?? 5540,
      passcode: doc.bridge?.passcode ?? 20202021,
      discriminator: doc.bridge?.discriminator ?? 3840,
      storage: doc.bridge?.storage ?? ".matter",
    },
    devices,
  };
}

/** Route an incoming MQTT message to whichever device cares. Returns what changed, or null. */
export function route(devices, topic, payload) {
  for (const device of devices) {
    if (topic === device.stateTopic) {
      const on = relayToOnOff(envelopeValue(payload));
      if (on === null || on === device.on) return null;
      device.on = on;
      return { device, change: "on", value: on };
    }
    if (topic === device.powerTopic) {
      const watts = Number(envelopeValue(payload));
      if (!Number.isFinite(watts) || watts === device.powerW) return null;
      device.powerW = watts;
      return { device, change: "power", value: watts };
    }
  }
  return null;
}
