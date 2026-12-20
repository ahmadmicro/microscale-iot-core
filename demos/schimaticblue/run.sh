#!/usr/bin/env bash
# SchimaticBlue demonstration: bring the whole stack up from cold.
#
#   ./demos/schimaticblue/run.sh            # start everything and seed 48 h of history
#   ./demos/schimaticblue/run.sh --no-seed  # skip the backfill
#
# Leaves running: broker (1883/9001), TimescaleDB + sink + read API (8090),
# the simulator, and the dashboard on http://localhost:8080
set -euo pipefail
cd "$(dirname "$0")/../.."
ROOT="$PWD"
BUILD="$ROOT/demos/schimaticblue/build"

echo "==> python environment"
[ -d .venv ] || python3 -m venv .venv
# shellcheck disable=SC1091
. .venv/bin/activate
pip install -q -r sdk/requirements.txt pyyaml

echo "==> broker"
(cd deploy && docker compose up -d)

echo "==> data platform (TimescaleDB + sink + read API on :8090)"
(cd deploy/historian && PG_PASSWORD=${PG_PASSWORD:-sbedemo} \
  MQTT_HOST=${MQTT_HOST:-host.docker.internal} docker compose up -d)

echo "==> dashboard (validated build, SchimaticBlue theme)"
rm -rf "$BUILD" && mkdir -p "$BUILD"
cp dashboard/index.html dashboard/app.js dashboard/style.css dashboard/icon.svg \
   dashboard/sw.js "$BUILD/"
cp -r dashboard/vendor "$BUILD/"
python tools/build_dashboard.py demos/schimaticblue/site-sbe.yaml \
  --theme demos/schimaticblue/theme-sbe.yaml --out-dir "$BUILD"

echo "==> simulator"
pkill -f "demos.schimaticblue.simulator" 2>/dev/null || true
nohup python -u -m demos.schimaticblue.simulator > /tmp/sbe-sim.log 2>&1 < /dev/null &
disown
sleep 4
sed 's/^/    /' /tmp/sbe-sim.log

if [ "${1:-}" != "--no-seed" ]; then
  echo "==> seeding 48 h of history"
  until curl -sf http://localhost:8090/health > /dev/null; do sleep 2; done
  python -m demos.schimaticblue.seed_history
fi

echo "==> serving the dashboard on http://localhost:8080"
pkill -f "http.server 8080" 2>/dev/null || true
# --directory rather than a subshell cd, and </dev/null + disown so the server does not
# keep this script attached: without both, run.sh never returns to the prompt even though
# every service came up correctly.
nohup python3 -m http.server 8080 --directory "$BUILD" > /tmp/sbe-dash.log 2>&1 < /dev/null &
disown
sleep 2

cat <<TXT

Ready.
  Dashboard    http://localhost:8080
  Read API     http://localhost:8090/sbe-demo/latest
  Carbon       http://localhost:8090/sbe-demo/energy?device=main-meter&bucket=1%20hour

  Force a grid failure:   python -m demos.schimaticblue.outage on
  Restore the grid:       python -m demos.schimaticblue.outage auto
TXT

exit 0
