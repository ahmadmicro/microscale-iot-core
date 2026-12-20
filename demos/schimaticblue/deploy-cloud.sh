#!/usr/bin/env bash
# Host the SchimaticBlue demonstration on the Microscale IoT cloud stack.
#
#   ./demos/schimaticblue/deploy-cloud.sh
#
# Onboards `sbe-demo` as a client site on the running cloud stack (deploy/cloud), points
# the simulator at EMQX with a real edge credential rather than the anonymous dev broker,
# and seeds 48 h of history through the same authenticated path.
#
# The stack must already be up:
#   cd deploy/cloud && ./deploy.sh init --local   # or --domain <host> for a real box
#   ./deploy.sh up
set -euo pipefail
cd "$(dirname "$0")/../.."
ROOT="$PWD"
CLOUD="$ROOT/deploy/cloud"
SITE="sbe-demo"

[ -f "$CLOUD/.env" ] || {
  echo "no deploy/cloud/.env — run ./deploy.sh init first (see docs/cloud-hosting.md)" >&2
  exit 1
}
set -a; . "$CLOUD/.env"; set +a

# The public base the CLIENT will use. On a real box with TLS this is https://<domain>
# and the broker URL must be wss://, because an HTTPS page cannot open a ws:// socket.
if [ "${NGINX_TEMPLATE_DIR:-}" = "./nginx/templates-https" ]; then
  BASE="${PUBLIC_BASE:-https://$DOMAIN}"; WS="wss://$DOMAIN/mqtt"
else
  PORT="${HTTP_PORT:-80}"
  BASE="${PUBLIC_BASE:-http://$DOMAIN$([ "$PORT" = 80 ] || echo ":$PORT")}"
  WS="ws://$DOMAIN$([ "$PORT" = 80 ] || echo ":$PORT")/mqtt"
fi

# Derive the hosted spec from the single local one rather than keeping a second copy
# that drifts: only the broker and api endpoints differ.
SRC="$ROOT/demos/schimaticblue/site-sbe.yaml"
GEN="$ROOT/demos/schimaticblue/build/site-sbe-cloud.yaml"
mkdir -p "$(dirname "$GEN")"
sed -e "s|^broker: .*|broker: $WS|" -e "s|^api: .*|api: $BASE/api|" "$SRC" > "$GEN"
echo "==> hosted spec: broker=$WS api=$BASE/api"

echo "==> onboarding $SITE"
"$CLOUD/deploy.sh" site "$SITE" --spec "$GEN" --theme "$ROOT/demos/schimaticblue/theme-sbe.yaml" \
  | tee /tmp/sbe-onboard.txt

EDGE="$(grep -A1 'EDGE GATEWAY token' /tmp/sbe-onboard.txt | tail -1 | tr -d ' ')"
[ -n "$EDGE" ] || { echo "could not read the edge token from the onboarding output" >&2; exit 1; }

echo "==> pointing the simulator at EMQX on ${MQTT_PORT:-1883} with the edge credential"
. "$ROOT/.venv/bin/activate" 2>/dev/null || true
pkill -f "demos.schimaticblue.simulator" 2>/dev/null || true
SITE="$SITE" MQTT_HOST=localhost MQTT_PORT="${MQTT_PORT:-1883}" \
  MQTT_USERNAME=edge MQTT_PASSWORD="$EDGE" \
  nohup python -u -m demos.schimaticblue.simulator > /tmp/sbe-sim-cloud.log 2>&1 < /dev/null &
disown
sleep 5
sed 's/^/    /' /tmp/sbe-sim-cloud.log

echo "==> seeding 48 h of history through the authenticated broker"
SITE="$SITE" MQTT_HOST=localhost MQTT_PORT="${MQTT_PORT:-1883}" \
  MQTT_USERNAME=edge MQTT_PASSWORD="$EDGE" API="$BASE/api" \
  python -m demos.schimaticblue.seed_history

echo
echo "Hosted. The links to hand over are in /tmp/sbe-onboard.txt (operator and viewer)."
echo "  dashboard base   $BASE/s/$SITE/"
exit 0
