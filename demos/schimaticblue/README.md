# SchimaticBlue Energy: demonstration site

A complete, runnable industrial facility on iot-core. No hardware. Everything the client
sees on screen travels the same path a real site uses: adapter, canonical envelope,
retained MQTT topic, TimescaleDB, read API, dashboard.

Nothing here is demo-only plumbing above the simulator classes. Swap `MainMeter` for
`adapters/orno_we516.py` pointed at a real Modbus meter and the dashboard, historian and
carbon endpoint above it do not change. That substitutability is the point of the demo.

## Run it

```bash
./demos/schimaticblue/run.sh
```

Brings up the broker, TimescaleDB, the historian sink and read API, the simulator and the
dashboard, then backfills 48 hours of history. Takes about a minute from cold.

```
Dashboard    http://localhost:8080
Read API     http://localhost:8090/sbe-demo/latest
Carbon       http://localhost:8090/sbe-demo/energy?device=main-meter&bucket=1%20hour
```

## The site

A light industrial facility: offices plus a production hall, grid supply with a diesel
standby set. Ten devices covering the demonstration scope recommended in the feasibility
response, across every acquisition pattern.

| Device | Stands in for | Proves |
|---|---|---|
| `main-meter` | Orno WE-516, RS-485 Modbus | Incoming supply, and the `src` tag the carbon split rests on |
| `submeter-hvac`, `submeter-production` | Orno WE-516, Modbus | Electricity sub-metering |
| `relay-nonessential` | Shelly Plus 1PM, Wi-Fi | The command path, with acknowledgement |
| `genset-01` | SmartGen HGM6120 controller | Scope 1 source data and fuel burn |
| `tank-01` | Ultrasonic tank level | Fuel reconciliation |
| `env-office-01`, `env-plant-01` | Aqara WSDCGQ11LM, Zigbee | Battery-powered environmental sensing |
| `occ-office-01` | Aqara RTCGQ11LM, Zigbee | Occupancy |
| `water-01` | Pulse-output flow meter | The `medium` dimension on flow |

The facility is one physical model, not ten independent random-number generators. Sub-meters
sum to the main meter, the generator runs only while the grid is out, diesel burns only
while the generator runs, and the energy counter advances by exactly power times interval.
An energy consultant reading the screen closely will find it consistent.

## What to show, in order

**1. It is live, and it is one data model.** Open the dashboard. Five pages off one
canonical schema: Overview, Energy, Carbon, Environment, History. Every card on every page
is bound to a topic of the form `ms/<site>/<device>/<channel>/<metric>`. Nothing on the
analytics side needed to know what kind of sensor produced any of it.

**2. Force a grid failure.**

```bash
python -m demos.schimaticblue.outage on
```

Watch the Overview page: the source badge flips to `generator`, frequency drops to 49.7 Hz,
the generator card goes to `running` after the changeover dead time, and the diesel counter
starts advancing. This is the moment that makes Scope 1 versus Scope 2 concrete, because
the attribution happens at the point of measurement rather than being reconstructed later.

```bash
python -m demos.schimaticblue.outage auto     # restore
```

**3. Shed a load from the dashboard.** Toggle "Non-essential Load" on the Overview page.
The main meter drops by 2.6 kW within a second, and if the generator is running its loading
and fuel rate drop with it. The command is acknowledged, and the resulting state carries the
`cid` of the command that caused it, so a controller can match an observed change to the
instruction it issued instead of inferring causation from timing.

**4. The history is real.** The History page draws from TimescaleDB through the read API,
server-side bucketed. The production trace shows two shifts with a lunch dip, HVAC follows
the daily temperature curve, and diesel steps up during outages. A year of minute data
aggregates in the database rather than crossing the wire.

**5. The carbon endpoint, which is what SBE actually builds on.**

```bash
curl "http://localhost:8090/sbe-demo/energy?device=main-meter&bucket=1%20hour" | jq
```

Per bucket: energy split by source and labelled by scope, site fuel burn in litres, and the
meter's own cumulative counter delta as the audit total to reconcile the split against.

Over the seeded 48 hours the facility runs roughly 17% generator, and the generator's output
works out at about 3.3 kWh per litre, which is where a real diesel set sits. Those are the
two numbers a consultant will sanity-check first.

## Reconciliation, stated honestly

The per-source split is an estimate derived from instantaneous power samples; the counter
delta is what the meter itself counted. They agree to within `1/n`, where `n` is the number
of samples in the bucket, because the counter delta is computed as `max - min` and therefore
spans `n-1` of the `n` sampling intervals.

On live one-second data that is 1.7% at a one-minute bucket and 0.03% at one hour. Use a
bucket of fifteen minutes or more on live data and the residual is below half a percent. On
the 48-hour backfill, which is sampled every fifteen minutes, the same artefact is larger,
so demonstrate reconciliation on live data and use the backfill for trends.

This is a property of the endpoint, not of the demo, and it is worth stating to SBE before
they find it. It is also trivially fixable if their methodology needs the counter to be
authoritative: take the delta across bucket boundaries rather than within them.

## Files

```
site_state.py     the facility model: one physical site, pure function of time
simulator.py      ten device adapters on the iot-core SDK
seed_history.py   48 h backfill, published with past source timestamps
outage.py         presenter control over the grid
site-sbe.yaml     dashboard authoring spec, validated at build time
theme-sbe.yaml    SchimaticBlue branding
run.sh            brings the whole stack up
```

## Hosting it

The demo runs hosted on the same stack a paying client would use: nginx with Let's Encrypt,
EMQX with JWT authentication and per-site topic ACLs, TimescaleDB, and the read API behind
`/api`. `deploy/cloud/deploy.sh` automates it.

**On a real box** (any VPS with Docker and a domain pointed at it):

```bash
cd deploy/cloud
./deploy.sh init --domain iot.microscale.ng --email ops@microscale.ng
./deploy.sh up
./deploy.sh tls                       # once DNS resolves
cd ../.. && ./demos/schimaticblue/deploy-cloud.sh
```

**Locally first**, which is how it was verified here:

```bash
cd deploy/cloud && ./deploy.sh init --local && ./deploy.sh up
cd ../.. && ./demos/schimaticblue/deploy-cloud.sh
```

`deploy-cloud.sh` derives the hosted dashboard spec from the same `site-sbe.yaml` used
locally, changing only the broker and API endpoints, so there is no second spec to drift.
It onboards `sbe-demo` as a client site, repoints the simulator at EMQX using a real
365-day edge credential instead of the anonymous dev broker, and seeds history through the
authenticated path.

Onboarding prints three things: the edge-gateway token that would live on the site box, an
operator link, and a read-only viewer link. The token is carried in the link and remembered
by the browser after first open, so the link is sent once over a private channel.

### What hosting demonstrates that localhost cannot

Site isolation is enforced at the broker and the API, not in application code. Verified on
the running stack with SchimaticBlue's own dashboard token:

| Request | Result |
|---|---|
| `sbe-demo` token reads `sbe-demo` | `200` |
| `sbe-demo` token reads another client's site | `403` |
| No token | `401` |

That is the answer to "who else can see our data", and it is worth showing rather than
asserting. The same token governs the broker subscription, the read API and the dashboard
files, so there is one credential to reason about.

### Before the link goes to a client

**It must be on a real box.** The stack above was verified in `--local` mode: the link is
`http://localhost:8880/...` and works only on the machine running it. A client link needs a
VPS, a subdomain, `./deploy.sh tls`, and the simulator running on that box rather than on a
laptop that gets closed. `deploy.sh tls` is the one step not yet exercised here, because it
needs a domain that actually resolves.

**It must not look like their real site.** Every reading carries `q: "simulated"`, the
canonical schema's own flag for synthetic data, on both live and backfilled readings, and
the dashboard is titled "SchimaticBlue Energy (Demonstration)". Without that a fabricated
facility is served under the client's name with nothing in the data distinguishing it from
instrumentation. Check both before sending a link.

### Data hygiene before a paying client shares the box

The demo seeds real history into the hosted database, alongside any other site. That is
correct for a demonstration, but `sbe-demo` should be removed, or its tokens reissued,
before the same box carries a paying client. `./deploy.sh backup` first.

## Four defects this demo surfaced, all fixed

Found while building it. Each was a real product defect, not a demo artefact.

1. **The broker dropped bulk replays.** Neither `deploy/mosquitto.conf` nor the EMQX config
   set a queue limit, so both ran on the default of 1000 queued messages per subscriber.
   Seeding 48 hours lost 22% of readings with no error raised anywhere. A gateway replaying
   a long outage spool would lose data the same way, silently, which is precisely what
   store-and-forward exists to prevent. Fixed in both: `max_queued_messages 200000`
   (mosquitto) and `EMQX_MQTT__MAX_MQUEUE_LEN` (cloud compose).

2. **The service worker pinned the app shell permanently.** `dashboard/sw.js` was
   cache-first for the shell under a hardcoded cache name, so a browser that had ever
   opened a dashboard at that origin kept running the JavaScript it cached the first time.
   A rebuilt dashboard reached nobody and the only cure was clearing site data. Now
   stale-while-revalidate, with `skipWaiting` and `clients.claim` so a new worker takes
   over instead of waiting for a tab that is never closed. Offline still works; a deploy
   lands on the next load.

3. **PWA install was broken on any gated deployment.** `index.html` carried a static
   `<link rel="manifest">`, which the browser fetches with no credentials and no query
   string, before any script runs. On the hosted stack nginx gates the manifest, so the
   fetch returned 401 and the dashboard could not be installed to a home screen. `app.js`
   already had code to append the token, but it ran too late to matter. The link is now
   created in `app.js` once the token is known, so the single fetch that happens carries
   it. The gate is unchanged: the manifest is still 401 without a token.

4. **The dashboard build accepted unknown card keys.** An unquoted comma in a YAML flow
   mapping turned `title: Site load, last 24 h` into a truncated title plus a stray
   `last 24 h: null`, and the build passed. Validation now rejects unrecognised card and
   page keys. `tests/test_build_dashboard.py` pins this, including a test that the
   allowlist stays a superset of the properties `app.js` actually reads, so the check
   cannot drift out of date.
