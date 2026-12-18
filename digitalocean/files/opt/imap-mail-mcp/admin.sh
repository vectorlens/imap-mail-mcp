#!/bin/bash
# The connector's admin commands, run inside its container: imap-mail-mcp connections | revoke <account> |
# feedback | audit.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "ERROR: run as root" >&2; exit 1; }
exec docker exec imap-mail-mcp imap-mail-mcp "$@"
