#!/bin/bash
# Daily (imap-mail-mcp-backup.timer): a consistent copy of the connector's SQLite database, kept 7 days. The copy
# holds the stored mailbox passwords encrypted with the key in /etc/imap-mail-mcp/env, which is not in it.
set -euo pipefail
DB=/var/lib/imap-mail-mcp/state.sqlite3
DIR=/var/backups/imap-mail-mcp
KEEP=7

install -d -m 0700 "$DIR"
umask 077
name="state-$(date +%Y%m%d-%H%M%S).sqlite3"
tmp=$(mktemp "$DIR/.partial.XXXXXX")
trap 'rm -f "$tmp" "$tmp.gz"' EXIT
# .backup copies a consistent snapshot while the connector keeps writing (WAL included).
sqlite3 "$DB" ".timeout 30000" ".backup '$tmp'"
[ "$(sqlite3 "$tmp" 'PRAGMA integrity_check;')" = ok ] || { echo "ERROR: backup failed its integrity check" >&2; exit 1; }
gzip -9 "$tmp"
mv "$tmp.gz" "$DIR/$name.gz"
find "$DIR" -maxdepth 1 -name 'state-*.sqlite3.gz' -printf '%T@ %p\n' | sort -rn | tail -n +$((KEEP + 1)) |
  cut -d' ' -f2- | xargs -r rm -f
echo "backup $DIR/$name.gz ($(du -h "$DIR/$name.gz" | cut -f1))"
