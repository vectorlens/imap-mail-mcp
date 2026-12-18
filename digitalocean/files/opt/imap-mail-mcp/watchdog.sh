#!/bin/bash
# Every 2 minutes (imap-mail-mcp-watchdog.timer): Docker restarts a container that exits, but not one whose
# healthcheck fails while it keeps running; this restarts those.
set -euo pipefail
docker ps --quiet --filter label=com.docker.compose.project=imap-mail-mcp --filter health=unhealthy |
  while read -r id; do
    echo "restarting unhealthy container $(docker inspect --format '{{.Name}}' "$id")"
    docker restart --time 20 "$id" > /dev/null
  done
