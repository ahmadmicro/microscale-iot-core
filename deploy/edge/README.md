# Edge gateway — on-site translation box (Pi 4 / mini-PC)

One box per site. It runs the family bridges (Zigbee2MQTT + our canonical bridges) and
typed adapters (Modbus), publishing canonical topics to the site's broker — local during
commissioning, the production EMQX (deploy/emqx/) once the site goes live.

## Provisioning (once per box)

1. Flash Raspberry Pi OS Lite (64-bit); enable SSH.
2. `curl -fsSL https://get.docker.com | sh && sudo usermod -aG docker $USER`
3. Copy this repo (or just `deploy/edge/` + `sdk/` + `adapters/` + `schema/`) to the box.
4. `mkdir config` and copy in the site's bridge configs (start from `adapters/*.yaml`);
   set the broker host, and the EMQX **edge token** as the MQTT password once on EMQX.
5. Plug in the radios/converters and pin their paths (udev): ZB-GW04 → `ZIGBEE_DONGLE`,
   USB-RS485 → `RS485_ADAPTER`. `ls -l /dev/serial/by-id/` gives stable names.
6. Enable what the site needs:
   `SITE=acme-lagos docker compose --profile zigbee --profile tasmota --profile modbus up -d`

## Outage behaviour (the "zero data loss" gate)

- **Broker unreachable**: SDK-based adapters (Modbus meter) spool readings to the
  `spool` volume on disk and replay them in `seq` order marked `q:stale` on reconnect —
  surviving process restarts and power cuts, not just network blips.
- **Zigbee/Tasmota devices**: their last state is retained by the broker; the bridges
  are stateless translators, so they resync from the device's next report.
- **Reboot**: everything is `restart: unless-stopped` under Docker, which starts on boot.

## Zigbee2MQTT settings that matter

In the z2m data volume's `configuration.yaml`: set `availability: true` (drives
`$online`), the site's MQTT broker + edge token, and `permit_join: false` after
commissioning. Pair Aqara sensors close to the coordinator (see catalog notes).

## Cameras (profile `cameras`)

Three services: **Frigate** (records, detects, and bundles go2rtc for live view), a local
**edge-broker** for Frigate's MQTT, and **frigate-bridge**, which turns detections into
canonical readings upstream. Only cameras that pass `catalog/_class.cameras.yaml` (RTSP +
ONVIF, no vendor cloud) belong here.

1. Put the cameras on their own VLAN with no internet route, and give each a DHCP
   reservation — the IPs are in `frigate/config.yml`.
2. `cp .env.example .env` and fill in the camera credentials and `FRIGATE_MEDIA` (the large
   disk: a 4 MP camera recording continuously is ~43 GB/day).
3. Edit `frigate/config.yml`: one go2rtc main + sub stream and one `cameras:` entry per
   camera (stream paths are in each `catalog/<model>.yaml`), and the detector matching the
   box's accelerator — mapping its device in `docker-compose.yml` too.
4. Copy `adapters/frigate_bridge.yaml` to `config/`, set the site broker + edge token, and
   make each camera's `name:` and `zones:` match `frigate/config.yml` exactly.
5. `SITE=acme-lagos docker compose --profile cameras up -d`, open `https://<box>:8971`
   (the admin password is printed once in `docker compose logs frigate`), redraw the zones on
   the live image, and copy their coordinates back into `config.yml`.
6. Check it end to end:
   `mosquitto_sub -h 127.0.0.1 -p 1884 -t 'frigate/#' -v` — Frigate's raw view;
   `mosquitto_sub -h <broker> -t 'ms/<site>/+/+/security.motion' -v` — canonical.

What reaches the canonical contract: `environment.occupancy` (people in view, per camera and
per zone channel), `security.vehicles`, `security.motion`, `security.recording`,
`security.sound` (cameras with `audio: true` in the bridge config), `security.transcript`
(cameras with `transcription: true`), and `$online` per camera.

Audio is **on by default**: recordings keep sound, sound detection runs on every camera with
a mic, and transcription runs on this box. Transcripts are forwarded upstream only for
cameras with `transcription: true` in `config/frigate_bridge.yaml`. Before go-live: signage
that mentions audio and the client's written acceptance — see
[the cameras guide, Audio](../../docs/cameras.md#6-audio). A camera without a mic needs
`audio: { enabled: false }` in `frigate/config.yml`. Video does not — live view and footage stay on Frigate, reached over
WebRTC (8555) and the authenticated API (8971). Keep the edge broker off the uplink: Frigate
publishes JPEG snapshots on `frigate/#`.

### Remote live view (dashboard camera tiles)

Remote viewers reach the cameras through the cloud host over WireGuard — the box is behind
carrier NAT, so nothing can connect to it directly. Onboarding the site with `--video-index`
([cloud hosting, 5b](../../docs/cloud-hosting.md#5b-camera-sites--remote-live-view)) prints
everything this end needs:

1. `sudo apt install wireguard`, save the printed config as `/etc/wireguard/wg0.conf` (it
   holds this box's private key — `chmod 600`), `sudo systemctl enable --now wg-quick@wg0`.
   `ping 10.77.0.1` should answer.
2. Put the printed `EDGE_VPN_IP` and `FRIGATE_WEBRTC_CANDIDATE` in `.env`, then
   `docker compose --profile cameras up -d`.

`video-gateway` is the only thing listening on the tunnel, and it forwards exactly one go2rtc
call (`POST /api/webrtc` with a bare stream name). If the tunnel is down at boot only that
container waits for it — Frigate and recording do not depend on the VPN. With `EDGE_VPN_IP`
unset the gateway binds to loopback: cameras work on site, with no remote viewing.

Outage behaviour: Frigate and the PoE switch belong on the essential bus with the gateway —
recording through a power cut is the point. If Frigate stops, every camera goes `$online:
false` (the bridge watches `frigate/available`), rather than looking healthy on stale state.
