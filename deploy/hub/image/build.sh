#!/bin/bash
# Build the Microscale hub SD-card image (README.md beside this file).
#
#   sudo deploy/hub/image/build.sh [--out DIR] [--cache DIR] [--images-dir DIR] [--allow-dirty]
#   deploy/hub/image/build.sh --check        # check the bundle and files, touch nothing (no root)
#
# It takes the official Raspberry Pi OS Lite 64-bit image (pinned in base.env, checked by SHA-256),
# loop-mounts it, chroots in (qemu-user-static on a non-arm64 host), installs Docker + the compose
# plugin, puts the hub bundle in /opt/microscale-hub and enables the boot service. It never puts a
# hub's secrets in the image: factory.json goes on each card at stocking time.
#
# Downloads, all at build time: the base image (base.env), Docker's apt key and packages
# (download.docker.com), and Debian/Raspberry Pi apt indexes. Container images are NOT pulled:
# with --images-dir, every *.tar in it (made by `docker save` of linux/arm64 images on a host that
# has them) is put on the card and loaded on first boot; without it, the hub pulls and builds its
# images on first boot, which needs the internet once.
#
# Needs Linux, root, and: curl sha256sum xz losetup parted e2fsck resize2fs git chroot rsync.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(git -C "$HERE" rev-parse --show-toplevel)"
OUT="$REPO/deploy/hub/image/out"
CACHE="$REPO/deploy/hub/image/cache"
IMAGES_DIR=""
ALLOW_DIRTY=0
CHECK=0
GROW="${GROW:-2G}"     # room for Docker and the hub's images before Pi OS expands to the card

# what the hub needs from the repo (docker-compose.yml builds from the repo root; lan-web
# serves ../../dashboard)
BUNDLE_PATHS=(sdk schema adapters hub dashboard deploy/hub)

while [ $# -gt 0 ]; do
  case "$1" in
    --out) OUT="$2"; shift 2 ;;
    --cache) CACHE="$2"; shift 2 ;;
    --images-dir) IMAGES_DIR="$2"; shift 2 ;;
    --allow-dirty) ALLOW_DIRTY=1; shift ;;
    --check) CHECK=1; shift ;;
    *) echo "usage: $0 [--out DIR] [--cache DIR] [--images-dir DIR] [--allow-dirty] | --check" >&2; exit 2 ;;
  esac
done

# shellcheck source=base.env
. "$HERE/base.env"

say() { echo "build: $*"; }
die() { echo "build: $*" >&2; exit 1; }

check_bundle() {
  local p
  for p in "${BUNDLE_PATHS[@]}"; do
    [ -e "$REPO/$p" ] || die "the bundle path $p is missing from the repo"
  done
  for p in microscale-hub.service microscale-hub-rescan.service microscale-hub-rescan.timer \
           microscale-hub-status.service 99-microscale-hub-radios.rules microscale-hub.txt; do
    [ -f "$HERE/files/$p" ] || die "files/$p is missing"
  done
  [ -f "$REPO/hub/firstboot.py" ] || die "hub/firstboot.py is missing"
  [ -x "$REPO/deploy/hub/hubctl" ] || die "deploy/hub/hubctl is not executable"
  # a hub's own settings or secrets must never go in the shared image; the only tracked files
  # allowed there are the .gitignore and the LoRaWAN templates (no secrets: ChirpStack reads
  # them from config/secrets/lorawan.env, written per hub by setup)
  if git -C "$REPO" ls-files deploy/hub/config \
      | grep -v -e '^deploy/hub/config/.gitignore$' -e '^deploy/hub/config/lorawan/' | grep -q .; then
    die "deploy/hub/config holds tracked files besides .gitignore and lorawan/: they would go on every card"
  fi
  [ -n "$BASE_URL" ] || die "base.env: BASE_URL is empty"
  say "bundle and files check out (base: $BASE_URL)"
}

if [ "$CHECK" = 1 ]; then check_bundle; exit 0; fi

[ "$(uname -s)" = Linux ] || die "needs Linux (loop devices): on a Mac, run it in a privileged Linux VM or container (README.md)"
[ "$(id -u)" = 0 ] || die "needs root (loop devices, mount, chroot)"
for t in curl sha256sum xz losetup parted e2fsck resize2fs git chroot rsync; do
  command -v "$t" >/dev/null || die "needs $t"
done
case "$(uname -m)" in
  aarch64|arm64) ;;
  *) [ -e /proc/sys/fs/binfmt_misc/qemu-aarch64 ] || die "not an arm64 host and no qemu-aarch64 binfmt: install qemu-user-static and binfmt-support" ;;
esac
check_bundle

VERSION="$(git -C "$REPO" describe --always --dirty --tags)"
if git -C "$REPO" status --porcelain -- "${BUNDLE_PATHS[@]}" | grep -q .; then
  [ "$ALLOW_DIRTY" = 1 ] || die "uncommitted changes in the bundle: commit them, or --allow-dirty for a test image"
fi

# ── the base image ───────────────────────────────────────────────────────────
mkdir -p "$CACHE" "$OUT"
BASE_XZ="$CACHE/$(basename "$BASE_URL")"
if [ ! -f "$BASE_XZ" ]; then
  say "downloading $BASE_URL"
  curl -fL --retry 3 -o "$BASE_XZ.part" "$BASE_URL"
  mv "$BASE_XZ.part" "$BASE_XZ"
fi
if [ -n "${BASE_SHA256:-}" ]; then
  echo "$BASE_SHA256  $BASE_XZ" | sha256sum -c - >/dev/null || die "the base image does not match BASE_SHA256 in base.env"
else
  # not pinned yet: check against the .sha256 file published beside it, then ask for it to be pinned
  want="$(curl -fsSL "$BASE_URL.sha256" | awk '{print $1}')"
  got="$(sha256sum "$BASE_XZ" | awk '{print $1}')"
  [ -n "$want" ] && [ "$want" = "$got" ] || die "the base image does not match its published .sha256"
  say "base image checked against its published .sha256; pin it: BASE_SHA256=$got in base.env"
fi

# ── loop-mount a copy ────────────────────────────────────────────────────────
WORK="$(mktemp -d)"
IMG="$WORK/microscale-hub.img"
MNT="$WORK/mnt"
LOOP=""
cleanup() {
  set +e
  for m in dev/pts dev proc sys boot/firmware ""; do
    mountpoint -q "$MNT/$m" && umount -l "$MNT/$m"
  done
  [ -n "$LOOP" ] && losetup -d "$LOOP"
  rm -rf "$WORK"
}
trap cleanup EXIT

say "unpacking the base image"
xz -dc "$BASE_XZ" > "$IMG"
truncate -s "+$GROW" "$IMG"
parted -s "$IMG" resizepart 2 100%
LOOP="$(losetup -fP --show "$IMG")"
e2fsck -pf "${LOOP}p2" || [ $? -le 1 ]
resize2fs "${LOOP}p2"
mkdir -p "$MNT"
mount "${LOOP}p2" "$MNT"
mount "${LOOP}p1" "$MNT/boot/firmware"

# ── the bundle ───────────────────────────────────────────────────────────────
say "putting the hub bundle ($VERSION) in /opt/microscale-hub"
DEST="$MNT/opt/microscale-hub"
mkdir -p "$DEST"
if [ "$ALLOW_DIRTY" = 1 ]; then
  (cd "$REPO" && git ls-files -z --cached --others --exclude-standard -- "${BUNDLE_PATHS[@]}" \
    | rsync -a --from0 --files-from=- ./ "$DEST/")
else
  git -C "$REPO" archive --format=tar HEAD -- "${BUNDLE_PATHS[@]}" | tar -x -C "$DEST"
fi
rm -rf "$DEST/deploy/hub/image"                 # the build itself is not needed on a hub
chmod 700 "$DEST/deploy/hub/config"
echo "$VERSION" > "$MNT/etc/microscale-hub-release"

if [ -n "$IMAGES_DIR" ]; then
  mkdir -p "$DEST/images"
  for t in "$IMAGES_DIR"/*.tar; do
    [ -f "$t" ] || continue
    say "shipping the container image $(basename "$t") (loaded on first boot)"
    cp "$t" "$DEST/images/"
  done
fi

install -m 644 "$HERE"/files/*.service "$HERE"/files/*.timer "$MNT/etc/systemd/system/"
install -m 644 "$HERE/files/99-microscale-hub-radios.rules" "$MNT/etc/udev/rules.d/"
install -m 644 "$HERE/files/microscale-hub.txt" "$MNT/boot/firmware/"
rm -f "$MNT/boot/firmware/ssh" "$MNT/boot/firmware/ssh.txt" "$MNT/boot/firmware/factory.json"

# ── Docker, in the image's own arm64 userland ────────────────────────────────
say "installing Docker and the compose plugin"
mount -t proc proc "$MNT/proc"
mount --rbind /sys "$MNT/sys"
mount --rbind /dev "$MNT/dev"
# the image's resolv.conf may be a symlink into /run: keep it as it is and put a plain file in its place
cp -a "$MNT/etc/resolv.conf" "$WORK/resolv.conf.saved" 2>/dev/null || true
rm -f "$MNT/etc/resolv.conf"
cp -L /etc/resolv.conf "$MNT/etc/resolv.conf"
printf '#!/bin/sh\nexit 101\n' > "$MNT/usr/sbin/policy-rc.d"     # start no service in the chroot
chmod 755 "$MNT/usr/sbin/policy-rc.d"

chroot "$MNT" /bin/bash -euo pipefail -s -- "${DOCKER_VERSION:-}" <<'CHROOT'
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends ca-certificates curl gnupg
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
echo "deb [arch=arm64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $VERSION_CODENAME stable" \
  > /etc/apt/sources.list.d/docker.list
apt-get update
v="${1:+=$1}"
apt-get install -y --no-install-recommends "docker-ce$v" "docker-ce-cli$v" containerd.io \
  docker-buildx-plugin docker-compose-plugin
systemctl enable docker.service containerd.service microscale-hub.service microscale-hub-rescan.timer
systemctl disable ssh.service 2>/dev/null || true       # Pi OS turns it on if boot/ssh exists
apt-get clean
rm -rf /var/lib/apt/lists/*
CHROOT

rm -f "$MNT/usr/sbin/policy-rc.d"
rm -f "$MNT/etc/resolv.conf"
if [ -e "$WORK/resolv.conf.saved" ] || [ -L "$WORK/resolv.conf.saved" ]; then cp -a "$WORK/resolv.conf.saved" "$MNT/etc/resolv.conf"; fi

# ── pack ─────────────────────────────────────────────────────────────────────
cleanup_mounts() {
  local m
  for m in dev proc sys boot/firmware ""; do
    umount -R "$MNT/$m" 2>/dev/null || umount -l "$MNT/$m" 2>/dev/null || true
  done
}
cleanup_mounts
e2fsck -pf "${LOOP}p2" || [ $? -le 1 ]
losetup -d "$LOOP"; LOOP=""
NAME="microscale-hub-$VERSION.img.xz"
say "compressing to $OUT/$NAME"
xz -T0 -6 -c "$IMG" > "$OUT/$NAME"
(cd "$OUT" && sha256sum "$NAME" > "$NAME.sha256")
say "done: $OUT/$NAME ($(du -h "$OUT/$NAME" | cut -f1))"
