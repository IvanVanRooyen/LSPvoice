#!/usr/bin/env bash
# Nightly backup of the private data (credentials, settings, inventory, transcripts, reviews,
# issues, queue and settings logs): ./backup.sh <backup folder> [days to keep]
#
# Run as root from cron or a systemd timer. The archive holds credentials and call text: keep the
# backup folder owner-only, on encrypted storage, and copy it off the host as engineering decides
# (docs/production.md, decisions). The archive is consistent enough for this data (append-only logs
# and small JSON files written atomically).
set -euo pipefail

DEST="${1:?usage: ./backup.sh <backup folder> [days to keep]}"
KEEP_DAYS="${2:-30}"
cd "$(dirname "$0")"
DATA="$(grep -E '^LSPCARE_DATA=' .env | cut -d= -f2-)"
[ -d "$DATA/private" ] || { echo "No private data at $DATA/private"; exit 1; }

umask 077
mkdir -p "$DEST"
archive="$DEST/lspvoice-private-$(date +%Y%m%d-%H%M%S).tar.gz"
tar -czf "$archive" -C "$DATA" private
find "$DEST" -name 'lspvoice-private-*.tar.gz' -mtime "+$KEEP_DAYS" -delete
echo "Backed up to $archive"
