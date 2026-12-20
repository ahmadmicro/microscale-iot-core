# Cameras — choosing, buying, installing and viewing them

*For whoever designs, quotes, buys for, or commissions a camera site. Assumes the
[installer guide](installer-guide.md) for the gateway box itself; the deep detail lives in the
files this guide links to, and this is the map between them.*

Cameras are integrated the same way as every other device here: something must turn the
vendor's world into the canonical contract. What is different is that **most cameras on the
market cannot be integrated at all** — and that video is far too heavy to put on MQTT.

## 1. Why most cameras fail, and the one rule that follows

The common cheap camera (UBox is the example we started from) works perfectly in its own app,
live view and recordings included. That proves the camera streams — but over a **private P2P
relay** that only the vendor's app speaks. There is no API, no local stream, nothing to
integrate short of reverse-engineering an app that the next update can break.

So cameras have a gate, like every other catalog device
([`catalog/_class.cameras.yaml`](../catalog/_class.cameras.yaml)):

> **A camera passes only if it serves RTSP and ONVIF Profile S on the LAN, with the site's
> internet connection unplugged.**

It **fails** if it is:

- **P2P-app only** — UBox/UBIA and most no-name cameras.
- **Battery-powered, any brand** — Reolink Argus/Go, Tapo C400/C420, Ring, Blink. They sleep
  between events and push clips to the vendor cloud; there is no always-on stream to pull.
- **A "4G solar" all-in-one** — same reason, plus carrier NAT.

The gate is about the *protocol*, not the brand, so a model is checked on a real unit before it
is trusted — the probe is in [§10](#10-bench-testing-a-model).

## 2. How a camera site works

```
camera ──RTSP──► Frigate (go2rtc · record · detect) ──MQTT──► edge-broker ──► frigate_bridge ──► ms/<site>/…
  (VLAN)            │  on the edge box                    (stays on site)        (canonical, to the cloud)
                    └── WebRTC live view ──► dashboard camera tile
```

- **Frigate** (open-source NVR, runs in Docker on the edge box) records every camera to local
  disk, runs object detection (people, vehicles) on each camera's low-resolution sub stream,
  and publishes what it sees on MQTT. It bundles **go2rtc**, which opens each camera once and
  re-streams it to recording, detection and browsers — cheap cameras often fail with several
  direct clients.
- **[`adapters/frigate_bridge.py`](../adapters/frigate_bridge.py)** turns Frigate's topics into
  canonical readings, one config row per camera ([`frigate_bridge.yaml`](../adapters/frigate_bridge.yaml)).
- **Video never enters the canonical contract.** The cloud receives small facts; footage stays
  on the edge box and live view goes peer-to-peer. This is what makes cameras workable over a
  metered 4G link.

What reaches the contract (schema v1.2):

| Metric | Meaning | From Frigate |
|---|---|---|
| `environment.occupancy` | people in view — the same metric a PIR sensor feeds, so a room rolls up into one number | `frigate/<camera>/person` |
| `security.vehicles` | cars + motorcycles + trucks in view (summed) | `frigate/<camera>/car` … |
| `security.motion` | motion now (stays on ~30 s after it stops) | `frigate/<camera>/motion` |
| `security.recording` | recorder armed | `frigate/<camera>/recordings/state` |
| `security.sound` | the most urgent sound heard now: `alarm`, `gunshot`, `glass_break`, `shouting`, `speech`, `animal` or `none` (cameras with a mic) | `frigate/<camera>/audio/<label>` |
| `security.transcript` | what was said, as text — only from cameras set to forward it, never retained | `frigate/<camera>/audio/transcription` |
| `$online` | the camera's stream is reaching Frigate | `frigate/<camera>/status/<role>`; all cameras go offline if Frigate stops |

Frigate **zones** (areas drawn on the image — "driveway", "pedestrian gate") become their own
**channels** on the camera device, with their own counts.

## 3. The product range

Three tiers by price and installation. Everything below integrates identically — through
Frigate — so tiers differ in price, supply and risk, not in integration cost.

| Slot | Residential — Wi-Fi | Prosumer — PoE (default) | Commercial — PoE |
|---|---|---|---|
| Indoor fixed | Tapo C110 | Reolink E1 Pro | Hikvision DS-2CD2143G2-I dome |
| Indoor pan/tilt | **Tapo C210** | **Reolink E1 Zoom** | Dahua / Imou pan-tilt |
| Outdoor fixed | **Tapo C320WS** | **Reolink RLC-510A** / RLC-520A | **Hikvision DS-2CD2043G2-I**, **Dahua IPC-HFW2441S-S** |
| Outdoor PTZ / zoom | Tapo C510W | **Reolink RLC-823A** (PTZ), RLC-811A (5× zoom) | Hikvision / Dahua PTZ |
| Wide area (yards, car parks) | — | Reolink Duo 2 PoE (dual lens) | Hikvision ColorVu / PanoVu |
| Doorbell | — | **Reolink Video Doorbell PoE** | Hikvision DS-KV6113 |
| Recorder | Frigate on the edge box | Frigate on the edge box | Frigate; a vendor NVR optional |

**Bold** models have catalog entries (CANDIDATE: gate passed on vendor documentation, bench
pending); the rest are listed as aliases or are next in line.

- **Residential — Tapo (TP-Link).** Cheapest, sold at retail, fine indoors. Needs the vendor
  app (and a TP-Link account) once for setup; Wi-Fi only, no PoE.
- **Prosumer — Reolink.** The default for small business and anything outdoors: RTSP, ONVIF,
  a documented HTTP API, no cloud account at any point, PoE across the range, and the most
  widely used brand in the Frigate/Home Assistant community. Longer supply line (§8).
- **Commercial — Hikvision / Dahua.** Best hardware, the widest range (colour night vision,
  on-camera AI, licence-plate and thermal models) and the strongest Lagos supply chain:
  installers, spares and stock everywhere. Integration surface is the deepest of all
  (ISAPI / CGI APIs, standard ONVIF playback). Carries the security and regulatory caveats
  in §4.
- **Imou** is Dahua's consumer line — a possible Tapo alternative, but RTSP varies by model:
  only a model that passes the probe gets in.

## 4. How the brands compare

| | Tapo | Reolink | Hikvision | Dahua |
|---|---|---|---|---|
| Position | Consumer | Prosumer / SMB | Professional | Professional |
| Price | Lowest | Low–mid | Mid–high (Hilook: budget) | Mid–high |
| Local access | RTSP + ONVIF after a cloud-account setup | RTSP, ONVIF, HTTP API — no cloud ever | RTSP, ONVIF S/G/T, ISAPI | RTSP, ONVIF, CGI API |
| Recordings on the camera | App only | HTTP API (`reolink_aio`) | ISAPI + ONVIF playback | CGI API |
| PoE | No | Yes | Yes | Yes |
| Night image | Adequate | Good | Best (ColorVu) | Very good (WizColor) |
| Lagos channel | Retail + TP-Link dealers | No official local distributor | Dominant | Dominant |
| Security record | Some CVEs | Some CVEs | CVE-2021-36260, exploited at scale | CVE-2021-33044/33045, exploited |
| US NDAA §889 | — | — | Restricted | Restricted |
| Integrator firmware stability | Lowest | Medium | Highest | High |

**Security** is handled by the architecture, not by brand choice: every camera sits on its own
VLAN with no internet route, and only Frigate talks to it (§5). That is mandatory for
Hikvision/Dahua and good practice for all. **NDAA** is not technical: it matters only to
clients tied to US funding or ownership (US-funded NGOs, development-finance projects, US
subsidiaries). **Ask before quoting the commercial tier**, and record the answer per client.

## 5. Designing a site

- **Wired beats Wi-Fi.** Anything outdoors or business-critical is PoE: one cable for power
  and data, no Wi-Fi to drop. Wi-Fi models are the residential tier only.
- **Power through outages.** The PoE switch and the edge box go on the essential bus or a UPS
  — recording through a power cut is the point, since that is when sites get broken into.
  Wi-Fi cameras need their adapters *and* the access point on that bus too.
- **Off-grid / remote spots.** Never a battery or 4G-solar camera. Build the kit instead: a
  wired PoE camera + PoE injector + a small solar/battery supply (or the site inverter) + a 4G
  router. The camera stays a standard RTSP device.
- **Isolation.** Cameras on their own VLAN, no internet route, no port-forwarding, UPnP off,
  vendor cloud (Hik-Connect, Dahua P2P, Reolink UID) off.
- **Streams.** Detect and live-view on the **sub stream**; record the **main stream**. 4K/8 MP
  cameras send H.265 on main, which browsers cannot play.
- **Zones.** Plan them with the client at survey time — they become dashboard channels
  ("people at the gate", "vehicles in the driveway"), and are redrawn on the live image at
  commissioning.

## 6. Audio

Most of the range has a microphone; a separate audio system is only for special cases.

| Camera | Mic | Speaker (two-way talk) |
|---|---|---|
| Tapo C210, C320WS | Yes | Yes |
| Reolink E1 Zoom, RLC-823A, Video Doorbell | Yes | Yes (823A adds a siren) |
| Reolink RLC-510A / 520A / 810A | Yes | No |
| Hikvision DS-2CD2043G2-**I** | **No** | No — specify the **-IU** (the "U" is the mic) |
| Dahua IPC-HFW2441S-S | **Usually no** | No — audio variants exist; check the datasheet |

**For the commercial tier, specify the audio variant when ordering** — it is easy to miss and
cannot be added later. Every catalog entry records `audio: {mic, speaker}`.

**The defaults: audio is recorded, sounds are detected, speech can be transcribed.**

- **Audio recording is on** for every camera with a mic — recordings keep the sound track.
  To keep one camera silent (a staff room, a toilet corridor), override its record preset as
  commented at the top of [`frigate/config.yml`](../deploy/edge/frigate/config.yml).
- **Sound detection is on.** Frigate listens for alarms (fire, smoke, car), glass breaking,
  gunshots, yelling, voices and barking; the bridge reports the most urgent as
  `security.sound`, and the tile shows it (alarms, gunshots and glass breaking in red).
- **Transcription is available on site.** Frigate transcribes speech on the edge box — no
  cloud service — when someone views a camera live in Frigate or presses *Transcribe* on a
  recorded speech event; the text is searchable in Frigate. It is not a continuous log. The
  default model (`small`) is English and CPU-only; `large` (whisper) handles more languages
  and translation but wants a GPU. The model downloads once on first use, so the box needs
  internet that first time.
- **Transcripts leave the site per camera only.** A camera's bridge row with
  `transcription: true` forwards transcripts to the cloud as `security.transcript`: they
  appear as a fading caption on that camera's dashboard tile, and the historian stores them
  with the camera's other readings. Off by default.
- **Live audio** is one tap away on the tile: tiles start muted (browsers only autoplay
  silent video) and show an unmute button once the stream has delivered sound.

**Because audio is on by default, consent is a go-live checklist item, not an option.**
Recorded audio captures conversations — far more intrusive than video — and the Nigeria
Data Protection Act 2023 applies. Before a camera site goes live:

1. **Signage** at each entrance that says the area is under video **and audio** recording.
2. The client's **written acceptance** of audio recording, and — separately — of transcript
   forwarding for each camera where `transcription: true` is set.
3. Cameras covering places where people reasonably expect privacy set to silent.
4. For workplaces, the client takes legal advice; employees' conversations are the sensitive
   case.

**When a separate audio system *is* right:** high-quality capture where conversation matters
(meeting rooms, customer counters) — a proper microphone wired into a camera's audio-in
terminal (many Hikvision/Dahua models have one) beats the built-in mic — or public-address
announcements. For security and evidence, the camera microphones are enough.

**Two-way talk** (speaking through the camera) is supported by go2rtc on Tapo and the Reolink
doorbell but is not yet on the dashboard tile.

## 7. Devices and accessories

Per site, besides the cameras:

| Item | Spec | Why |
|---|---|---|
| **Edge box** | ≤ 4 cameras: Raspberry Pi 5 + Hailo-8L. 6–16 cameras: Intel N100/N305 mini PC, 16 GB RAM | Runs Frigate. Detection is the expensive part; the Intel box also decodes video in hardware |
| **Recording disk** | SSD/HDD sized below — never the boot card | Frigate's `FRIGATE_MEDIA` |
| **PoE switch** | 802.3af per camera, **802.3at (PoE+) for PTZ** (RLC-823A); budget ~60 W for 6 cameras; VLAN-capable (managed or smart) | One cable per camera, and the camera VLAN |
| **UPS / essential bus** | Covers switch + edge box (+ AP for Wi-Fi models) | Record through outages |
| **Router with VLANs** | Camera VLAN with no WAN route | Isolation (§5) |
| **4G router + data SIM** | For sites without fixed internet, and for testing | The edge box's uplink; WireGuard runs on the edge box, not the router |
| **Cabling** | Outdoor-rated Cat6, RJ45 ends, junction boxes, cable glands | Glands are the usual water path into an IP66 camera |
| **microSD cards** | High-endurance, per camera that has a slot | Camera-side fallback recording |
| **Off-grid kit** (if needed) | PoE injector + small solar panel/battery, or a feed from the site inverter | Remote cameras without mains |

**Disk sizing.** A 4 MP camera at ~4 Mbit/s fills about **43 GB a day** recording
continuously. The default retention in the Frigate template is 2 days continuous, 7 days of
motion, 14–30 days of detections/alerts: budget roughly **250–500 GB per camera** to start,
and adjust once real motion levels are known. Disk runs out long before compute does.

## 8. Buying

**For test units, buy locally now:**

- **Tapo** — [Jumia Nigeria](https://www.jumia.com.ng/slp/tp-link-tapo-camera) (seen Oct 2026:
  C320WS ~₦70,000, pan/tilt models from ~₦69,000). Buy from listings Jumia sells itself or a
  verified seller, to avoid grey-market units with region-locked firmware.
- **Reolink** — [Ubuy Nigeria](https://www.u-buy.com.ng/brand/reolink) (imports to order) or
  [Jiji.ng](https://jiji.ng/387-cctv-cameras/reolink) Lagos sellers (5 MP PoE ~₦110,000).
  Fine for a bench kit; do not rely on the warranty.
- **Hikvision, Dahua** — any Lagos CCTV installer or distributor. Buying them through that
  channel *is* part of the test: the channel is this tier's advantage.

**For volume:**

- **Tapo** — Lagos TP-Link distributors: [Presten Systems](https://prestensys.com/tp-link-products-shop-nigeria)
  (Ikeja, sales@prestensys.com), [CCTech](https://crowncrystaltech.com/product/tp-link-switches-dealer-in-nigeria-price/)
  (Ikeja), NEPTECH Ltd, [Microview](https://microviewng.com/tp-link/). They are mostly networking
  dealers — **confirm they carry the Tapo camera line**, and ask TP-Link which distributors are
  authorised, since that is what carries the warranty.
- **Reolink** — no official Nigerian distributor found. Apply to the
  [Reolink partner program](https://reolink.com/distributor-reseller/) (reviewed in ~2 business
  days; a startup tier gives 15% off MSRP with no minimum order) and ask whether they ship to
  Nigeria; otherwise their Middle East & Africa distributors in Dubai —
  [Shouki](https://shoukinet.com/distribution/reolink-dubai), [Terrabyt](https://www.terrabyt.com/reolink-distributor-dubai).
- **Hikvision, Dahua** — the local installer/distributor channel, which usually already holds
  import certification.

**SONCAP.** Importing in bulk needs a SONCAP product certificate per model, held by whoever
imports. Ask each distributor whether they hold it; its cost and lead time often decides
local-distributor vs. self-import. Record the outcome under `procurement:` in the model's
catalog entry.

## 9. Installing and commissioning

Edge side — full steps in [`deploy/edge/README.md`](../deploy/edge/README.md#cameras-profile-cameras):

1. Cameras on the camera VLAN with DHCP reservations. Per camera, **before anything else**:
   - **Reolink** — enable RTSP and ONVIF (Network > Advanced > Server Settings; newer
     firmware ships them **off**).
   - **Tapo** — create the *Camera Account* in the app (Advanced Settings).
   - **Hikvision** — activate (set the password), then enable ONVIF **and add an ONVIF user**
     (Network > Advanced > Integration Protocol) — the admin login does not work for ONVIF.
   - **Hikvision / Dahua** — turn off the smart codec (H.264+/H.265+), the vendor cloud and UPnP;
     check firmware is past the CVE fixes in §4.
2. `deploy/edge/.env` from `.env.example`: camera credentials, `FRIGATE_MEDIA` on the big disk.
3. [`deploy/edge/frigate/config.yml`](../deploy/edge/frigate/config.yml): one go2rtc main + sub
   stream and one camera entry per camera (stream paths are in each catalog entry), and the
   detector for the box's hardware.
4. `config/frigate_bridge.yaml`: one row per camera — `name:` and `zones:` must match Frigate's
   config exactly; they are the join key.
5. `docker compose --profile cameras up -d`; open `https://<box>:8971`, redraw the zones on the
   live image, copy them back.
6. Check: `mosquitto_sub -h 127.0.0.1 -p 1884 -t 'frigate/#' -v` (Frigate's raw view), then the
   canonical `ms/<site>/+/+/security.motion` on the site broker.

Stream paths at a glance:

| Brand | Main stream | Sub stream | ONVIF port |
|---|---|---|---|
| Tapo | `rtsp://<u>:<p>@<ip>:554/stream1` | `/stream2` | 2020 |
| Reolink | `rtsp://<u>:<p>@<ip>:554/h264Preview_01_main` (`Preview_01_main` for H.265 models) | `…_sub` | 8000 |
| Hikvision | `rtsp://<u>:<p>@<ip>:554/Streaming/Channels/101` | `/102` | 80 |
| Dahua | `rtsp://<u>:<p>@<ip>:554/cam/realmonitor?channel=1&subtype=0` | `subtype=1` | 80 |

## 10. Bench testing a model

Every catalog camera is CANDIDATE until a real unit passes this, which takes about five minutes
(the probe in [`_class.cameras.yaml`](../catalog/_class.cameras.yaml)):

1. `nmap -p 80,443,554,2020,8000,8554,8899,9000 <ip>`
2. `ffprobe` the main and sub stream URLs.
3. ONVIF Device Manager (or `python -m onvif`): `GetStreamUri`, and `ContinuousMove` for PTZ.
4. **Unplug the site's WAN and repeat step 2.** Still streaming = PASS.

Then the benchmark: stream uptime over 7 days, Frigate person/vehicle detection recall, night
image at the distance the slot needs, PTZ latency where relevant, power draw on PoE. Write the
results into the entry's `benchmark:` field and promote it from CANDIDATE.

**The test kit** — one of each catalog candidate, which exercises the gate, the bridge, zones,
ONVIF PTZ, H.265 handling, every tier and the remote path:

| Camera | Tests |
|---|---|
| Tapo C210 | Residential tier, Camera Account flow, ONVIF PTZ on 2020, firmware drift |
| Tapo C320WS | Outdoor Wi-Fi + its Ethernet port, night image, 12 V power plan |
| Reolink RLC-510A | Default outdoor PoE, zones, people/vehicle counts, RTSP-off default |
| Reolink RLC-823A | PTZ on PoE+, H.265 main stream, autotracking |
| Reolink E1 Zoom | Indoor Reolink, SD recordings via `reolink_aio` |
| Reolink Video Doorbell PoE | Portrait stream; the button press (not yet integrated — §12) |
| Hikvision DS-2CD2043G2-**IU** | Commercial tier; ONVIF-user trap; ISAPI; the mic variant |
| Dahua IPC-HFW2441S-S (or its audio variant) | Commercial tier, head to head with the Hikvision |
| *Your existing UBox* | The gate's negative control — must FAIL |

Plus: an Intel N100 edge box with a 1 TB disk, an 8-port PoE switch with at least one PoE+
port, a 4G router + SIM (to test the remote path over carrier NAT), a UPS, spare microSD
cards and cables. **Trimmed kit:** RLC-510A, RLC-823A, Tapo C210, the Hikvision, the edge box
and the switch.

## 11. Viewing cameras remotely

Dashboard camera tiles (`type: camera` in the dashboard spec, with `stream:` and `device:`)
play live WebRTC and overlay online / motion / people from the canonical topics. They pause
when the tab is hidden, so a dashboard left open in the background costs no data.

Most sites are on 4G behind carrier NAT, so nothing can connect *to* the edge box. Remote
viewing therefore goes through the cloud host over WireGuard — full setup in
[cloud hosting §5b](cloud-hosting.md#5b-camera-sites--remote-live-view):

```
browser ──POST /video/<site>/webrtc──► cloud nginx ─/_authz─► WireGuard ─► edge video-gateway ─► go2rtc
browser ◄══ media, <domain>:20000+N ═► nginx stream ═══════► WireGuard ═══════════════════════► go2rtc
```

- The same dashboard token gates video as gates the data — one token, one site.
- Onboard a camera site with `./deploy.sh site <site> … --video-index N` (N = 2–63, a slot per
  site): it writes the cloud routes and prints the edge box's WireGuard config.
- **Bandwidth:** roughly 0.5–1 Mbit/s per viewer per camera on a sub stream, counted against
  the site's 4G data *and* the cloud host.

**Firewall / security groups (default-deny):**

| Where | Open | Protocol |
|---|---|---|
| Cloud host, inbound | 443, 80 (+ 22 from your IPs) | TCP |
| Cloud host, inbound — camera sites | 51820 | UDP |
| Cloud host, inbound — camera sites | 20002–20063 | **TCP and UDP** |
| Edge box | nothing inbound; outbound 443/TCP and 51820/UDP | — |

The media range bypasses the reverse proxy (WebRTC cannot be proxied) and must be open on
both protocols, or video fails or degrades.

## 12. Open items

- **Frigate config not yet booted on the real image.** The template targets Frigate 0.18 and
  passes YAML and compose validation; confirm on the first box — especially that `${VAR}`
  secrets expand inside go2rtc stream URLs and the WebRTC candidate. If not, put the values in
  directly (URL-encoded).
- **WireGuard over real 4G is untested.** The remote path was verified end to end on a
  simulated network; the first site confirms tunnel and media over a carrier.
- **Audio on real cameras is untested.** Sound detection, Opus live audio, the unmute button
  and transcript captions were verified against test streams; confirm detection accuracy and
  false alarms on the bench (§10), especially `speech` in busy spaces, and transcription
  quality on Nigerian English with the `small` model.
- **Forwarded transcripts are kept as long as every other reading.** The historian has no
  separate retention for `security.transcript`; a client that enables forwarding should get
  a retention period agreed and a TimescaleDB policy for it.
- **Two-way talk** is not on the dashboard tile yet.
- **Doorbell button presses** are not seen by Frigate; they need a small `reolink_aio` reader
  and a canonical metric of their own.
- **Every model is CANDIDATE** until benched (§10); procurement and SONCAP fields are TBD.
- **Recordings off the camera's SD card** (as opposed to Frigate's) need the vendor API —
  `reolink_aio`, ISAPI, Dahua CGI — and are not built yet.
