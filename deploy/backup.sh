#!/usr/bin/env bash
# Nightly backup of the private data (credentials, settings, inventory, transcripts, reviews, issues,
# queue and settings logs): ./backup.sh <backup folder> [days to keep]
#
# The archive holds API keys and call text, so it is encrypted with age (https://age-encryption.org)
# to the public key in BACKUP_AGE_RECIPIENT (.env); keep the private key off the VPS. Copy the
# encrypted files off the VPS as engineering decides. ./backup.sh --unencrypted <folder> writes plain
# tar.gz instead, only for a folder that is itself encrypted and owner-only.
# Run as root from cron or a systemd timer, as /srv/lspvoice/current/backup.sh (the live release).
# The archive is consistent enough for this data
# (append-only logs and small JSON files written atomically).
set -euo pipefail

PLAIN=0
if [ "${1:-}" = "--unencrypted" ]; then PLAIN=1; shift; fi
DEST="${1:?usage: ./backup.sh [--unencrypted] <backup folder> [days to keep]}"
KEEP_DAYS="${2:-30}"
cd "$(dirname "$0")"
env_value() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- || true; }
DATA="$(env_value LSPVOICE_DATA)"
[ -d "$DATA/private" ] || { echo "No private data at $DATA/private"; exit 1; }
RECIPIENT="$(env_value BACKUP_AGE_RECIPIENT)"
if [ "$PLAIN" = 0 ]; then
  [ -n "$RECIPIENT" ] || { echo "Set BACKUP_AGE_RECIPIENT (an age public key) in .env, or use --unencrypted."; exit 1; }
  command -v age >/dev/null || { echo "age is not installed (apt install age)."; exit 1; }
fi

umask 077
mkdir -p "$DEST"
stamp="$(date +%Y%m%d-%H%M%S)"
if [ "$PLAIN" = 1 ]; then
  archive="$DEST/lspvoice-private-$stamp.tar.gz"
  tar -czf "$archive" -C "$DATA" private
else
  archive="$DEST/lspvoice-private-$stamp.tar.gz.age"
  tar -czf - -C "$DATA" private | age -r "$RECIPIENT" -o "$archive"
fi
find "$DEST" -name 'lspvoice-private-*.tar.gz*' -mtime "+$KEEP_DAYS" -delete
echo "Backed up to $archive"
