#!/usr/bin/env bash
# Deploy (or roll back to) one released image: ./deploy.sh [--force] <commit>
#
# 1. Gets the image release.sh made for that commit (registry pull, or one already loaded).
# 2. Drains the agent: from now on new calls get Twilio's fallback message (the agent answers /voice
#    with 503 while /data/private/draining exists), so no call can start before the restart.
# 3. Waits until no call is in progress and nobody is in the queue (up to WAIT_MINUTES, default 30).
#    --force skips the wait, e.g. to roll back a broken release; calls in progress are cut.
# 4. Restarts agent and dashboard on the new image (the agent removes the drain file when it starts),
#    then checks the agent, the dashboard and, if VOICE_PUBLIC_URL is set in .env, the public path.
# The previous commit is printed first, so a rollback is: ./deploy.sh --force <previous commit>
set -euo pipefail

FORCE=0
if [ "${1:-}" = "--force" ]; then FORCE=1; shift; fi
TAG="${1:?usage: ./deploy.sh [--force] <commit>}"
WAIT_MINUTES="${WAIT_MINUTES:-30}"
cd "$(dirname "$0")"
[ -f .env ] || { echo "deploy/.env is missing (copy .env.production.example)"; exit 1; }
compose() { docker compose -f compose.production.yaml "$@"; }
env_value() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- || true; }

previous="$(env_value LSPVOICE_TAG)"
echo "Running now: ${previous:-none}. Deploying: $TAG"

# Get the image first, while calls carry on: a missing image stops here without touching anything.
image="$(env_value LSPVOICE_IMAGE):$TAG"
if ! LSPVOICE_TAG="$TAG" compose pull agent dashboard; then
  docker image inspect "$image" >/dev/null 2>&1 || { echo "Image $image is neither in the registry nor on this VPS."; exit 1; }
  echo "Using the image already on this VPS: $image"
fi
echo "Image digest: $(docker image inspect --format '{{index .RepoDigests 0}}' "$image" 2>/dev/null || docker image inspect --format '{{.Id}}' "$image")"

running=0
compose ps --status running --services 2>/dev/null | grep -qx agent && running=1
if [ "$running" = 1 ]; then
  compose exec -T agent sh -c 'touch /data/private/draining'
  undrain() { compose exec -T agent sh -c 'rm -f /data/private/draining' >/dev/null 2>&1 || true; }
  trap undrain EXIT   # an aborted deploy leaves the running agent taking calls again
  echo "Draining: new calls get the fallback message until the restart."
  is_idle() {
    compose exec -T agent python -c '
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

sed -i.bak -E "s/^LSPVOICE_TAG=.*/LSPVOICE_TAG=$TAG/" .env
grep -qE '^LSPVOICE_TAG=' .env || echo "LSPVOICE_TAG=$TAG" >> .env
compose up -d   # a new agent removes the drain file as it starts
trap - EXIT
compose exec -T agent sh -c 'rm -f /data/private/draining' >/dev/null 2>&1 || true   # same image: not recreated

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
check "agent /health" compose exec -T agent python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8101/health", timeout=4)' || ok=0
check "dashboard sign-in page" compose exec -T dashboard python -c 'import urllib.request; urllib.request.urlopen("http://localhost:8102/login", timeout=4)' || ok=0
public="$(env_value VOICE_PUBLIC_URL)"
if [ -n "$public" ]; then
  # Through the reverse proxy: Twilio's own path. A GET without Twilio's signature is refused by the
  # agent (405 or 403), which still proves the proxy reaches it; a proxy error (502/503/504) does not.
  check "public path $public/voice" sh -c "code=\$(curl -s -o /dev/null -w '%{http_code}' '$public/voice'); [ \"\$code\" != 000 ] && [ \"\$code\" -lt 500 ]" || ok=0
fi
if [ "$ok" = 1 ]; then
  echo "Deployed $TAG. Previous: ${previous:-none}."
  exit 0
fi
echo "Something did not come up. Logs: docker compose -f compose.production.yaml logs agent dashboard"
echo "Roll back with: ./deploy.sh --force ${previous:-<previous commit>}"
exit 1
