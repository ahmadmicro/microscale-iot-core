#!/bin/sh
# Fill the add-on's app/ folder from this repo, so the add-on folder builds on its own
# (Home Assistant builds an add-on from its folder only). Run before copying the add-on to a
# Home Assistant box's /addons share or publishing it.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
app="$here/microscale_iot_core/app"
rm -rf "$app"
mkdir -p "$app/sdk" "$app/adapters" "$app/schema"
cp -R "$root/sdk/iotcore" "$app/sdk/"
cp "$root/adapters/home_assistant_bridge.py" "$app/adapters/"
cp -R "$root/schema/canonical" "$app/schema/"
cp "$root/schema/ha-classes.yaml" "$app/schema/"
find "$app" -name __pycache__ -prune -exec rm -rf {} +
echo "add-on app/ filled from $root"
