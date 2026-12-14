#!/usr/bin/env bash
# Build and deploy the release in this folder: ./deploy.sh [--force]
#
# Run it from an unpacked release (the folder lspvoice-<release>/ from lspvoice-<release>.zip, e.g. 1.0), usually
# under /srv/lspvoice/releases/. No git or registry is needed. Steps (DEPLOY.md has the whole runbook):
# 1. Links .env here to the settings kept outside the releases (<home>/.env: the folder holding releases/,
#    e.g. /srv/lspvoice or /opt/lspvoice; or $LSPVOICE_HOME)
#    and checks the data folder it names.
# 2. Builds the image lspvoice:<release> from this folder while calls carry on.
# 3. Drains the running agent: from now on new calls get Twilio's fallback message (the agent answers
#    /voice with 503 while /data/private/draining exists), so no call starts before the restart.
# 4. Waits until no call is in progress and nobody is in the queue (up to WAIT_MINUTES, default 30).
#    --force skips the wait, e.g. to roll back a broken release; calls in progress are cut.
# 5. Starts agent and dashboard on the new image, checks them (and the public path, if VOICE_PUBLIC_URL
#    is set), and points <home>/current at this folder.
# Rolling back is the same command in the previous release's folder (printed at the end): its image is
# still on the VPS, so nothing is rebuilt.
set -euo pipefail

FORCE=0
if [ "${1:-}" = "--force" ]; then FORCE=1; shift; fi
WAIT_MINUTES="${WAIT_MINUTES:-30}"
cd "$(dirname "$0")"
HERE="$(pwd)"
# The folder holding .env, data/ and releases/: LSPVOICE_HOME if set; else the one this release sits in
# (<home>/releases/lspvoice-<release>) when it has a .env, as with /opt/lspvoice; else /srv/lspvoice.
PARENT="$(dirname "$(dirname "$HERE")")"
if [ -n "${LSPVOICE_HOME:-}" ]; then HOME_DIR="$LSPVOICE_HOME"
elif [ -f "$PARENT/.env" ]; then HOME_DIR="$PARENT"
else HOME_DIR=/srv/lspvoice; fi
COMMIT="$(cut -c1-7 VERSION)"
RELEASE="$(tr -d '[:space:]' < RELEASE 2>/dev/null || true)"
case "$COMMIT" in *[!0-9a-f]*|'') echo "VERSION is not a release commit: deploy from a release zip, not a checkout."; exit 1;; esac
case "$RELEASE" in [0-9]*.[0-9]*) ;; *) echo "RELEASE has no release number: deploy from a release zip, not a checkout."; exit 1;; esac

if [ ! -e .env ]; then
  [ -f "$HOME_DIR/.env" ] || { echo "No settings: create $HOME_DIR/.env from .env.example first (DEPLOY.md)."; exit 1; }
  ln -s "$HOME_DIR/.env" .env
fi
env_value() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- || true; }
DATA="$(env_value LSPVOICE_DATA)"
case "$DATA" in /*) ;; *) echo "LSPVOICE_DATA in .env must be an absolute path outside the release folders."; exit 1;; esac
[ -d "$DATA/private" ] || { echo "No data folder at $DATA/private (DEPLOY.md, first install)."; exit 1; }

running_image="$(docker compose ps --format '{{.Image}}' agent 2>/dev/null | head -1 || true)"
previous="${running_image#lspvoice:}"
echo "Running now: ${previous:-nothing}. Deploying: release $RELEASE (commit $COMMIT)"

# Build first, while calls carry on: a failed build stops here without touching anything.
docker compose build
echo "Image: $(docker image inspect --format '{{.Id}}' "lspvoice:$RELEASE")"

if docker compose ps --status running --services 2>/dev/null | grep -qx agent; then
  docker compose exec -T agent sh -c 'touch /data/private/draining'
  undrain() { docker compose exec -T agent sh -c 'rm -f /data/private/draining' >/dev/null 2>&1 || true; }
  trap undrain EXIT   # an aborted deploy leaves the running agent taking calls again
  echo "Draining: new calls get the fallback message until the restart."
  is_idle() {
    docker compose exec -T agent python -c '
import call_queue, sys
state = call_queue.read_state()
sys.exit(0 if not state["lines_in_use"] and not state["waiting"] else 1)' 2>/dev/null
  }
  if [ "$FORCE" = 0 ]; then
    deadline=$(( $(date +%s) + WAIT_MINUTES * 60 ))
    until is_idle; do
      if [ "$(date +%s)" -ge "$deadline" ]; then
        echo "Still busy after $WAIT_MINUTES minutes: not deploying (use --force to restart anyway)."; exit 1
      fi
      echo "A call is in progress or someone is waiting; checking again in 15 s..."; sleep 15
    done
  else
    is_idle || echo "--force: restarting now; calls in progress will be cut."
  fi
fi

docker compose up -d   # the new agent removes the drain file as it starts
trap - EXIT
docker compose exec -T agent sh -c 'rm -f /data/private/draining' >/dev/null 2>&1 || true   # same image: not recreated

check() {  # name, then a command that succeeds when that part is up
  local name="$1"; shift
  for _ in $(seq 1 30); do
    if "$@" >/dev/null 2>&1; then echo "  ok: $name"; return 0; fi
    sleep 2
  done
  echo "  FAILED: $name"; return 1
}
echo "Checking:"
ok=1
check "agent /health reports release $RELEASE" docker compose exec -T agent python -c "
import json, sys, urllib.request
health = json.load(urllib.request.urlopen('http://127.0.0.1:8101/health', timeout=4))
sys.exit(0 if health.get('release') == '$RELEASE' and health.get('version') == '$COMMIT' else 1)" || ok=0
check "dashboard sign-in page" docker compose exec -T dashboard python -c 'import urllib.request; urllib.request.urlopen("http://localhost:8102/login", timeout=4)' || ok=0
public="$(env_value VOICE_PUBLIC_URL)"
if [ -n "$public" ]; then
  # Through the reverse proxy: Twilio's own path. A GET without Twilio's signature is refused by the
  # agent (405 or 403), which still proves the proxy reaches it; a proxy error (502/503/504) does not.
  check "public path $public/voice" sh -c "code=\$(curl -s -o /dev/null -w '%{http_code}' '$public/voice'); [ \"\$code\" != 000 ] && [ \"\$code\" -lt 500 ]" || ok=0
fi
if [ "$ok" = 1 ]; then
  ln -sfn "$HERE" "$HOME_DIR/current"
  echo "Deployed release $RELEASE ($HERE). $HOME_DIR/current points here."
  [ -n "$previous" ] && [ "$previous" != "$RELEASE" ] && echo "To roll back: cd $(dirname "$HERE")/lspvoice-$previous && ./deploy.sh --force"
  exit 0
fi
echo "Something did not come up. Logs: docker compose logs agent dashboard"
[ -n "$previous" ] && echo "Roll back with: cd $(dirname "$HERE")/lspvoice-$previous && ./deploy.sh --force"
exit 1
