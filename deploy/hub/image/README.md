# The hub SD-card image

One image for every Pi 4 / Pi 5 hub. A card becomes a particular hub only when `factory.json` is
put on its boot partition at stocking time; the image itself holds no hub's secrets. Partners'
steps are in docs/hub.md "Flash an SD card".

## How it is built, and why this way

`build.sh` customises the **official Raspberry Pi OS Lite 64-bit (Bookworm) image**: it loop-mounts
a copy, chroots in (through qemu-user-static on an x86 host), installs Docker Engine and the
compose plugin from Docker's apt repository, puts the hub bundle in `/opt/microscale-hub`, installs
the boot service and udev rule, then packs `out/microscale-hub-<git describe>.img.xz` and its
`.sha256`.

Why not pi-gen or rpi-image-gen: both build the OS from Debian packages, which is a second OS
build to maintain and hours per run. Customising the published image starts from the same bits
anyone would flash, keeps Pi OS's own first-boot behaviour (the root partition grows to the card,
Imager's settings apply), and is one short script. It is reproducible to the extent that matters:
the base image is pinned by URL and SHA-256 (`base.env`), the bundle is `git archive HEAD` (a
dirty tree is refused unless `--allow-dirty`), and Docker's version can be pinned
(`DOCKER_VERSION`). The apt packages are whatever the mirrors serve that day, as with any apt
install.

```sh
sudo deploy/hub/image/build.sh                      # -> deploy/hub/image/out/
deploy/hub/image/build.sh --check                   # checks the bundle and files; no root, no download
sudo deploy/hub/image/build.sh --images-dir DIR     # also ship container images (below)
```

It needs Linux with loop devices, root, and `curl sha256sum xz losetup parted e2fsck resize2fs git
chroot rsync`, plus `qemu-user-static` and `binfmt-support` on a non-arm64 host. On a Mac, run it
in a Linux VM (or a privileged Debian container with those packages and `/dev` passed in).

**Downloads, all at build time:** the base image (`BASE_URL` in base.env, about 0.45 GB), Docker's
apt key and packages (download.docker.com, about 100 MB), and the Debian/Raspberry Pi apt indexes.
After the first build, put the SHA-256 it prints into `BASE_SHA256`.

**Container images are not pulled by the build.** Without `--images-dir`, the hub pulls
mosquitto, nginx, Zigbee2MQTT and OTBR and builds its own image on first boot, which needs the
internet once (a few hundred MB). With `--images-dir DIR`, every `*.tar` there goes on the card
and is loaded (then deleted) on first boot. Make them on a host that has the linux/arm64 images:

```sh
docker save -o DIR/microscale-hub.tar microscale-hub:local          # built for linux/arm64
docker save -o DIR/base.tar eclipse-mosquitto:2.0.20 nginx:1.27-alpine
```

The hub image is then not rebuilt on first boot (`HUBCTL_NO_BUILD=1`); a hand-run `./hubctl setup`
still rebuilds it as before.

## What is on the card

| Where | What |
|---|---|
| `/opt/microscale-hub/` | `sdk/ schema/ adapters/ hub/ dashboard/ deploy/hub/` from the repo; `deploy/hub/config/` empty, mode 700 |
| `/etc/systemd/system/microscale-hub.service` | every boot: `python3 -m hub.firstboot boot` |
| `microscale-hub-rescan.service` + `.timer` | runs setup again when a USB serial port comes or goes (udev), checked every 10 min too |
| `microscale-hub-status.service` | a status page on port 80 while the LAN dashboard is not up; not enabled |
| `/etc/udev/rules.d/99-microscale-hub-radios.rules` | a USB tty added or removed starts the rescan |
| boot partition: `microscale-hub.txt` | marks a hub card (`stock_hub.py --boot-dir` checks for it) |
| `/etc/microscale-hub-release` | the bundle's `git describe` |

SSH stays off (Pi OS's default); docs/hub.md says how a partner turns it on.

## What the boot service does

`hub/firstboot.py` (tests: `tests/test_firstboot.py`, against a temp directory standing for `/`):

1. `factory.json` on the boot partition is moved to `deploy/hub/config/factory.json` (written
   mode 600, fsynced) and deleted from the FAT partition. A card already holding a different
   hub's file refuses the new one.
2. The hostname becomes the hub serial (`hub-a2b3c4`, so `http://hub-a2b3c4.local/`).
3. `config/hub.yaml` is written from `hub.example.yaml`, with `interface: eth0` when a cable is in,
   else `wlan0`.
4. Shipped images are loaded, then `./hubctl setup` finds the radios and starts compose with the
   profiles it chose. Done once: `/var/lib/microscale-hub/setup-done`.

State goes to `/var/lib/microscale-hub/state.json` (`python3 -m hub.firstboot status`) and the
journal (`journalctl -u microscale-hub`). No `factory.json` and no `hub.key` is an error state with
the status page up, exit 0, no restart. A setup that fails (usually no internet on first boot)
exits 1 and systemd tries again every two minutes. Before a rescan runs setup it stops the radio
containers, so the probes do not talk over a running coordinator: plugging in a radio drops the
others for the half-minute setup takes.
