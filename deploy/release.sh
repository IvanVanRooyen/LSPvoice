#!/usr/bin/env bash
# Build a release image by hand, test it, and push it: ./release.sh <registry image> | --save
#   e.g. ./release.sh registry.example.com/lspvoice/lspvoice
#
# Run from a checkout of the repository at the commit to release. The image is built from that commit
# exactly (git archive: uncommitted and untracked files can't reach it) and tagged with it, which every
# call's transcript records. The voice-agent tests run inside the built image itself, without network
# or private data; the mock-backend tests (not part of the image) run against the same commit.
#
# Without a registry: ./release.sh --save writes lspvoice-<commit>.tar.gz to copy to the VPS, where
#   gunzip -c lspvoice-<commit>.tar.gz | docker load
# makes the image available to deploy.sh (set LSPVOICE_IMAGE=lspvoice in deploy/.env).
# Every release appends a line to release-log.txt: date, commit, image, digest.
set -euo pipefail

TARGET="${1:?usage: ./release.sh <registry image> | --save}"
cd "$(dirname "$0")/.."
COMMIT="$(git rev-parse HEAD | cut -c1-7)"   # the same 7 characters as VERSION
LOCAL="lspvoice:$COMMIT"
[ -z "$(git status --porcelain)" ] || echo "Note: the checkout has local changes or untracked files; the image is built from commit $COMMIT only."

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
git archive --format=tar HEAD | tar -x -C "$WORK"
# PYTHON_IMAGE=python:3.14-slim@sha256:<digest> ./release.sh ... pins the base image (Dockerfile).
docker build --pull --build-arg PYTHON_IMAGE="${PYTHON_IMAGE:-python:3.14-slim}" \
  -t "$LOCAL" "$WORK"
# git archive wrote the commit into VERSION (export-subst); every call records it as the code version.
stamped="$(docker run --rm --network none "$LOCAL" cut -c1-7 /app/VERSION)"
[ "$stamped" = "$COMMIT" ] || { echo "The image's VERSION says '$stamped', not $COMMIT: is VERSION export-subst in .gitattributes?"; exit 1; }

echo "Voice-agent tests inside the image (no network, no private data)..."
docker run --rm --network none --tmpfs /tmp -w /app/voice-agent \
  -e LSPVOICE_PRIVATE_DIR=/tmp/p -e LSPVOICE_RUNS_DIR=/tmp/r -e PYTHONDONTWRITEBYTECODE=1 \
  "$LOCAL" python -m unittest test_pilot test_claude test_stages test_harness test_pilot_loop test_dashboard \
  test_flows test_knowledge_edit test_flow_edit test_listening test_auth
echo "Mock-backend tests (same commit)..."
docker run --rm --network none --tmpfs /tmp -v "$WORK":/src:ro -w /src/mock-backend \
  -e LSPVOICE_PRIVATE_DIR=/tmp/p -e PYTHONDONTWRITEBYTECODE=1 \
  "$LOCAL" python -m unittest test_static_inventory test_vouchers

if [ "$TARGET" = "--save" ]; then
  docker save "$LOCAL" | gzip > "lspvoice-$COMMIT.tar.gz"
  digest="$(docker image inspect --format '{{.Id}}' "$LOCAL")"
  echo "$(date -u +%FT%TZ) $COMMIT $LOCAL $digest" >> release-log.txt
  echo "Saved lspvoice-$COMMIT.tar.gz (image $digest)."
  echo "On the VPS: gunzip -c lspvoice-$COMMIT.tar.gz | docker load; then ./deploy.sh $COMMIT"
else
  docker tag "$LOCAL" "$TARGET:$COMMIT"
  docker push "$TARGET:$COMMIT"
  digest="$(docker image inspect --format '{{index .RepoDigests 0}}' "$TARGET:$COMMIT")"
  echo "$(date -u +%FT%TZ) $COMMIT $TARGET:$COMMIT $digest" >> release-log.txt
  echo "Pushed $TARGET:$COMMIT ($digest). Tags can be overwritten in most registries: deploy.sh prints the"
  echo "digest it pulled, to compare with this one. On the VPS: ./deploy.sh $COMMIT"
fi
