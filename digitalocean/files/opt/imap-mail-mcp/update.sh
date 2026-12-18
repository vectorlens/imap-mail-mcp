#!/bin/bash
# Moves the connector to another version and restarts it; goes back to the running version if the new one does not
# become healthy. Connections, settings and secrets stay.
#   imap-mail-mcp-update           the latest release
#   imap-mail-mcp-update 0.3.0     a given version
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
# shellcheck source=lib.sh
. /opt/imap-mail-mcp/lib.sh

case ${1:-} in -h | --help) sed -n '2,5p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;; esac
[ "$(id -u)" = 0 ] || fail "run as root"
[ -f /etc/imap-mail-mcp/configured ] || fail "not set up yet: run imap-mail-mcp-setup first"
exec 9> /run/imap-mail-mcp-setup.lock
flock -n 9 || fail "a setup or update is running"

current=$(get_kv "$STACK_FILE" CONNECTOR_VERSION)
target=${1:-}
if [ -z "$target" ]; then
  say "looking up the latest release"
  docker pull --quiet "$CONNECTOR_IMAGE:latest" > /dev/null || fail "cannot pull $CONNECTOR_IMAGE:latest"
  target=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' \
    "$CONNECTOR_IMAGE:latest")
fi
[[ $target =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || fail "not a version: '$target'"
if [ "$target" = "$current" ]; then
  say "already on $current"
  exit 0
fi

say "image $CONNECTOR_IMAGE:$target"
if ! docker pull --quiet "$CONNECTOR_IMAGE:$target" > /dev/null; then
  docker image inspect "$CONNECTOR_IMAGE:$target" > /dev/null 2>&1 || fail "cannot pull $CONNECTOR_IMAGE:$target"
  warn "cannot reach the registry; using the copy of $target already on this droplet"
fi

say "restarting the connector: $current -> $target"
set_kv "$STACK_FILE" CONNECTOR_VERSION "$target"
compose up -d connector
if ! wait_healthy "$CONTAINER" 120; then
  tail -n 30 "$LOG_DIR/connector.log" >&2 || true
  set_kv "$STACK_FILE" CONNECTOR_VERSION "$current"
  compose up -d connector
  wait_healthy "$CONTAINER" 120 && fail "$target does not become healthy; $current runs again"
  fail "$target does not become healthy and $current does not come back either; log: $LOG_DIR/connector.log"
fi
docker image rm "$CONNECTOR_IMAGE:$current" > /dev/null 2>&1 || true
say "done: the connector runs $target"
