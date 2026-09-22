# Roadmap

From the working slice to the Layer-2 asset and (only when pulled) the Layer-3 product. Sequenced so
each phase is funded by, and deposits into, the two live engagements (SchimaticBlue energy/carbon
platform; Habeeb home-energy PoC). Discipline from the scalability model applies throughout: every
engagement adds ≥1 benchmarked catalog entry and ≥1 adapter; open the library, sell the running
service; don't build Layer 3 off a hunch.

## Phase 0 — Vertical slice ✅ DONE
Canonical schema (v1.0 draft) · adapter SDK · 3-device simulator · mobile PWA · MQTT broker.
Verified end-to-end: canonical telemetry flows, retained last-known works, relay control
round-trips, dashboard binds over MQTT-over-WebSocket. **This is the architecture, proven.**

## Phase 1 — First real devices + freeze the contract  ⟵ NEXT
Turn the simulator into real hardware and harden the IP.
- [x] **Generic Tasmota/ESPHome MQTT bridge** (config-driven, no per-device code) — covers the
      Wi-Fi smart plugs (Habeeb Cat-2). One bridge → every flashed plug. See `docs/device-integration.md` path B.
      *Built and verified round-trip against a simulated Tasmota device (`adapters/tasmota_bridge.py`);
      remaining: wire one real flashed plug.*
- [x] **Zigbee family via Zigbee2MQTT** — ZB-GW04 v1.2 USB coordinator on the edge host (works
      stock) and/or flashed ZB-GW03 Ethernet gateway; one generic `zigbee2mqtt` bridge (same
      pattern as the Tasmota bridge) unlocks the in-stock Zigbee switches, terminal blocks, and
      RGB bulbs as config rows. Candidate records: `catalog/zb-gw03.yaml`, `catalog/zb-gw04.yaml`.
      *Bridge built and verified round-trip against simulated Z2M (`adapters/zigbee2mqtt_bridge.py`),
      with Aqara sensor/plug/switch profiles and new canonical metrics (battery, pressure,
      illuminance, contact, leak); remaining: pair real hardware via a coordinator.*
- [x] **One Modbus meter adapter** (typed, e.g. Orno WE-516) — covers electricity sub-metering
      (SBE) and DIN-rail Cat-3. See `design/adapters/example_orno_we516.py`.
      *Built as designed: declarative `ModbusAdapter` base in the SDK + `adapters/orno_we516.py`
      register declaration; verified against a register-accurate Modbus TCP simulator with
      per-phase L1/L2/L3 channels; remaining: verify register map on a physical meter.*
- [x] **Freeze canonical schema v1.0** + add JSON-Schema validation of envelopes/descriptors in CI.
      *Frozen 2026-08-28 (tag `schema-v1.0`) after being battle-tested by three adapter families
      (medium, sensor, and light metrics all landed pre-freeze). `tests/` + GitHub Actions run the
      contract tests and all adapter integration suites against a real broker.*
- [ ] **First catalog entries**: bench each device vs a reference meter → `catalog/<model>.yaml`
      (measured accuracy, procurement, gate results). This is the compounding deposit.
- **Engagement payoff:** the Habeeb PoC "hero deliverable" (live V/A/W/kWh + programmatic relay)
  ships as this, not a throwaway script; SBE gets its first real Modbus sub-meter online.

## Phase 2 — Edge gateway + production security
Make it survive the real world and a hostile network.
- [x] **Edge-gateway packaging** (Pi / mini-PC): run bridges/adapters on-site; **local buffering to
      disk + store-and-forward + auto-resync** on reconnect (the `seq`/`q:stale` plumbing already exists).
      *Done in software: SDK disk spool (survives restarts/power cuts, replays in seq order marked
      `q:stale`, unit-tested) + `deploy/edge/` Docker packaging with per-family service profiles and a
      Pi provisioning guide. Remaining: burn-in on a physical Pi.*
- [x] **Swap Mosquitto → EMQX**: JWT authn, **per-topic ACLs** (a client token reads `ms/<their-site>/#`,
      writes only its `/cmd`), TLS fronted by nginx/certbot.
      *`deploy/emqx/` + `tools/mint_token.py` (device/edge/dashboard roles, ACL embedded in the token).
      Security model verified live against EMQX 5.8 (`tests/test_emqx_acl.py`): forged tokens refused,
      cross-site/cross-device spoofing blocked, dashboards can command but not fabricate readings.
      TLS is documented (nginx + certbot sample); certificates happen at deploy time.*
- [ ] **OTA firmware update** with rollback (a stated production requirement).
      *Plan: `docs/esp-idf-port-plan.md` (sequenced after the cloud work; edge gateway is the
      interim answer). Design fixed per family in `docs/ota.md` (Tasmota fleet OTA + safeboot; Z2M OTA with a
      pin-what-you-bench policy; A/B + health-gated rollback for our own ESP32 firmware).
      Implementation is firmware-side — lands with the first path-C device.*
- **Engagement payoff:** satisfies "zero data loss on outage" + "own your pipe, securely" gates.

## Phase 3 — Data platform (the API boundary)
Everything above ingestion; the clean hand-off to analytics.
- [x] **Time-series store** (TimescaleDB or InfluxDB): a sink subscribing to `ms/#` → history.
      *TimescaleDB (SQL is the analytics contract; metadata joins free). `historian/sink.py` ingests
      envelopes + `$meta`/`$online`; idempotent (q:stale replays and redeliveries dedupe).*
- [x] **History/read API** for dashboard charts and downstream consumers.
      *`historian/api.py` (FastAPI): device registry, latest-per-point, raw or time_bucket-aggregated
      history; optional bearer auth; deploy/historian compose (TSDB + sink + API).*
- [x] **Canonical → analytics API** — the stable contract SBE builds EMIS/carbon on (their scope).
      *The historian read API + direct SQL on the readings hypertable is that contract.*
- [x] **Carbon support**: derive Scope 1 (generator fuel) / Scope 2 (grid) from `src` tags + fuel
      metrics; expose per-source energy rollups.
      *`/​{site}/energy`: per-src Wh with scope labels, meter-counter audit total, fuel.consumed
      litres. Verified end-to-end (tests/test_historian.py): the src-split estimate reconciles
      exactly against the cumulative counter.*

## Phase 4 — Dashboard as a product
Harden the differentiator (the thing nobody ships cleanly: open + mobile + easy).
- [x] History charts (from Phase 3), **PWA push alerts** (abnormal-consumption threshold → notify).
      *Chart cards pull time_bucket aggregates from the historian API (avg line + min/max band, no
      chart library). Alerts: `alert: {below|above}` on any metric card raises an OS notification on
      the rising edge (opt-in bell). True background Web Push (VAPID server push with the app closed)
      is deferred — needs a push service alongside the historian.*
- [x] Per-client **theming/branding** build + scoped tokens; multi-page/multi-site.
      *`build_dashboard.py --theme client.yaml` stamps name/brand/logo/mode into the spec + PWA
      manifest (see `dashboard/themes/`). Multi-site = one authoring spec per site.*
- [x] Role-based views; author-time validation of specs against the metric registry.
      *`?role=viewer` hides operator pages and disables writes (UI scoping; real enforcement is the
      EMQX ACL). The build FAILS on unknown card types/metrics, wrong-site topics, or writes to
      non-writable metrics — verified end-to-end in a headless browser (live cards, chart page,
      relay round trip, role filtering).*
- [x] Decide open-source split of `dashboard/` vs. proprietary core.
      *Decided against a split: **Apache-2.0 on the whole repository**, `dashboard/` included. A
      canonical contract that other vendors are supposed to implement cannot also be the thing
      they have to licence — the moat is the hosted service and the catalog's measured benchmarks,
      not the source. See the licence note in [README.md](README.md).*

## Phase 5 — Layer 3 product (ONLY when pulled by repetition)
Package the asset as "Plaid/Twilio for energy-monitoring hardware."
- [ ] Adapter library + device catalog + SDK as the **open** substrate, with the *hosted* service
      (managed broker, historian, per-client dashboards, HEM planner) as the subscription. The
      code being free is what gets it into other people's hardware; running it is what bills.
- [ ] Curated China→Nigeria supply channel for vetted, non-cloud-locked devices.
- **Guard (from the strategy doc):** do NOT build this off one client and a hunch. Two demand
  signals ≠ product-market fit. Ship it only after the adapter-reuse % is high across several
  engagements — let it be *pulled* into existence.

## Cross-cutting, always-on
- **Every engagement** deposits ≥1 catalog entry + ≥1 adapter (contract it in the SOW).
- **Track adapter-reuse %** per new engagement — that number is the scaling curve; when it's high
  and repeatable, Phase 5 is justified.
- **Dual-use:** Microscale's own inverters/generators publish through the *same* canonical pipe via
  the `iotcore` SDK on their firmware (path C) — one asset, two revenue lines.

## Immediate next step
Build the **generic Tasmota bridge** and wire one real flashed plug end-to-end into the existing
dashboard — it's the shortest path from "simulated" to "a real device on a client's phone," and it
directly serves the Habeeb PoC. The Modbus adapter follows for SBE.
