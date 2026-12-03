#!/usr/bin/env bash
# Deploy (or roll back to) one tested image: ./deploy.sh <commit>
#
# Pulls the image CI built for that commit, waits until no call is in progress and nobody is waiting
# in the queue (a restart cuts live calls), restarts the agent and dashboard, and checks health.
# The previous commit is printed first, so a rollback is: ./deploy.sh <previous commit>
set -euo pipefail

TAG="${1:?usage: ./deploy.sh <commit>}"
WAIT_MINUTES="${WAIT_MINUTES:-30}"
cd "$(dirname "$0")"
[ -f .env ] || { echo "deploy/.env is missing (copy .env.production.example)"; exit 1; }
compose() { docker compose -f compose.production.yaml "$@"; }

previous="$(grep -E '^LSPVOICE_TAG=' .env | cut -d= -f2- || true)"
echo "Running now: ${previous:-none}. Deploying: $TAG"

# Pull first, while calls carry on: a missing image stops here without touching anything. An image
# copied over by hand (release.sh --save, then docker load) is used as it is.
if ! LSPVOICE_TAG="$TAG" compose pull agent dashboard; then
  img="$(grep -E '^LSPVOICE_IMAGE=' .env | cut -d= -f2-):$TAG"
  docker image inspect "$img" >/dev/null 2>&1 || { echo "Image $img is neither in the registry nor on this VPS."; exit 1; }
  echo "Using the image already on this VPS: $img"
fi

# Busy = a call in progress or someone waiting, read from the agent's own queue.json.
is_idle() {
  compose exec -T agent python -c '
import call_queue, sys
state = call_queue.read_state()
sys.exit(0 if not state["lines_in_use"] and not state["waiting"] else 1)' 2>/dev/null
}
if compose ps --status running --services 2>/dev/null | grep -qx agent; then
  deadline=$(( $(date +%s) + WAIT_MINUTES * 60 ))
  until is_idle; do
    if [ "$(date +%s)" -ge "$deadline" ]; then
      echo "Still busy after $WAIT_MINUTES minutes: not deploying. Try again at a quieter time."; exit 1
    fi
    echo "A call is in progress or someone is waiting; checking again in 15 s..."; sleep 15
  done
fi

sed -i.bak -E "s/^LSPVOICE_TAG=.*/LSPVOICE_TAG=$TAG/" .env
grep -qE '^LSPVOICE_TAG=' .env || echo "LSPVOICE_TAG=$TAG" >> .env

compose up -d   # agent and dashboard on the new image; caddy is left as it is
for _ in $(seq 1 30); do
  if compose exec -T agent python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8101/health", timeout=4)' 2>/dev/null; then
    echo "Deployed $TAG: the agent answers /health. Previous: ${previous:-none}."
    exit 0
  fi
  sleep 2
done
echo "The agent did not answer /health within a minute. Logs: docker compose -f compose.production.yaml logs agent"
echo "Roll back with: ./deploy.sh ${previous:-<previous commit>}"
exit 1
