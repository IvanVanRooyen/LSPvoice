#!/usr/bin/env bash
# Build a release image by hand, test it, and push it (no CI pipeline): ./release.sh <registry image>
#   e.g. ./release.sh registry.example.com/lspcare/lspvoice
#
# Run from a clean checkout of the commit to release (on a PC with Docker, or on the VPS itself).
# The image is tagged with the commit, which every call's transcript records. The offline tests run
# inside the new image, without network or private data, before anything is pushed.
#
# Without a registry: ./release.sh --save writes lspvoice-<commit>.tar.gz to copy to the VPS, where
#   gunzip -c lspvoice-<commit>.tar.gz | docker load
# makes the image available to deploy.sh (set LSPVOICE_IMAGE=lspvoice in deploy/.env).
set -euo pipefail

TARGET="${1:?usage: ./release.sh <registry image> | --save}"
cd "$(dirname "$0")/.."
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "The checkout has uncommitted changes: commit them first, so the image matches its tag."; exit 1
fi
COMMIT="$(git rev-parse --short=7 HEAD)"
LOCAL="lspvoice:$COMMIT"

docker build --build-arg GIT_COMMIT="$COMMIT" -t "$LOCAL" .

echo "Offline tests inside the image (no network, no private data)..."
TESTS="test_pilot test_claude test_stages test_harness test_pilot_loop test_dashboard test_flows test_knowledge_edit test_flow_edit test_listening test_auth"
docker run --rm --network none --tmpfs /tmp -v "$PWD":/src:ro -w /src/voice-agent \
  -e LSPCARE_PRIVATE_DIR=/tmp/p -e LSPCARE_RUNS_DIR=/tmp/r -e PYTHONDONTWRITEBYTECODE=1 \
  "$LOCAL" python -m unittest $TESTS
docker run --rm --network none --tmpfs /tmp -v "$PWD":/src:ro -w /src/mock-backend \
  -e LSPCARE_PRIVATE_DIR=/tmp/p -e PYTHONDONTWRITEBYTECODE=1 \
  "$LOCAL" python -m unittest test_static_inventory test_vouchers

if [ "$TARGET" = "--save" ]; then
  docker save "$LOCAL" | gzip > "lspvoice-$COMMIT.tar.gz"
  echo "Saved lspvoice-$COMMIT.tar.gz. On the VPS: gunzip -c lspvoice-$COMMIT.tar.gz | docker load; then ./deploy.sh $COMMIT"
else
  docker tag "$LOCAL" "$TARGET:$COMMIT"
  docker push "$TARGET:$COMMIT"
  echo "Pushed $TARGET:$COMMIT. On the VPS: ./deploy.sh $COMMIT"
fi
