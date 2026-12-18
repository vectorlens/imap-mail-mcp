#!/bin/bash
# Shared by setup.sh, update.sh and the MOTD; sourced, not run.

# shellcheck disable=SC2034  # used by the scripts that source this file
OPT=/opt/imap-mail-mcp
CONF=/etc/imap-mail-mcp
ENV_FILE=$CONF/env
STACK_FILE=$CONF/stack.env
CADDYFILE=$CONF/Caddyfile
LOG_DIR=/var/log/imap-mail-mcp
CONNECTOR_IMAGE=ghcr.io/vectorlens/imap-mail-mcp
CONTAINER=imap-mail-mcp
CONNECTOR_NAME="IMAP Mail"

say() { printf '==> %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# The value of KEY in an env file (KEY=value lines), empty when absent.
get_kv() {
  local file=$1 key=$2
  [ -f "$file" ] || return 0
  sed -n "s/^${key}=//p" "$file" | tail -n 1
}

# Sets KEY=value in an env file, keeping every other line (settings an administrator added stay).
set_kv() {
  local file=$1 key=$2 value=$3 tmp
  tmp=$(mktemp "$file.XXXXXX")
  if [ -f "$file" ]; then
    grep -v "^${key}=" "$file" > "$tmp" || true
  fi
  printf '%s=%s\n' "$key" "$value" >> "$tmp"
  chmod 0600 "$tmp"
  mv "$tmp" "$file"
}

compose() {
  docker compose --project-directory "$OPT" -f "$OPT/compose.yaml" --env-file "$STACK_FILE" "$@"
}

public_url() { get_kv "$ENV_FILE" MAILMCP_PUBLIC_URL; }

urlencode() {
  python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"
}

# Waits until the container's healthcheck says healthy; false after $2 seconds or when it is unhealthy.
wait_healthy() {
  local container=$1 timeout=$2 status
  for _ in $(seq 1 "$timeout"); do
    status=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
      "$container" 2>/dev/null || echo missing)
    case $status in
      healthy) return 0 ;;
      unhealthy) return 1 ;;
    esac
    sleep 1
  done
  return 1
}

# How to add the connector to Claude and ChatGPT, for the MCP URL $1.
print_connect() {
  local mcp_url=$1 name encoded
  name=$(urlencode "$CONNECTOR_NAME")
  encoded=$(urlencode "$mcp_url")
  cat <<EOF

MCP server URL:
  $mcp_url

Add to Claude (opens the "Add custom connector" dialog filled in; the connector then appears in the desktop and
mobile apps too):
  https://claude.ai/customize/connectors?modal=add-custom-connector&connectorName=$name&connectorUrl=$encoded

Claude Team or Enterprise: only an owner can add it, once for everyone:
  https://claude.ai/admin-settings/connectors?modal=add-custom-connector&connectorName=$name&connectorUrl=$encoded

ChatGPT (plans with developer mode):
  1. Settings > Apps > Advanced settings: turn on Developer mode.
  2. Settings > Apps > Create app: name "$CONNECTOR_NAME", MCP server URL as above, authentication OAuth.
  3. Sign in with your mailbox address and its password (an app password where your provider uses them).
EOF
}
