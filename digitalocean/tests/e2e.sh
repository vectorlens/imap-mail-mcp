#!/bin/bash
# Inside a provisioned and set-up test VM (root): checks the running droplet stack as a customer and Claude meet it.
#   bash e2e.sh mcp.example.test
# Expects TLS_MODE=internal: Caddy's own CA, whose root certificate the checks trust.
set -euo pipefail
DOMAIN=${1:?give the connector domain used in the setup}
ROOT_CA=/var/lib/imap-mail-mcp-caddy/data/caddy/pki/authorities/local/root.crt
failures=0
ok() { printf '[PASS] %s\n' "$*"; }
bad() { printf '[FAIL] %s\n' "$*"; failures=$((failures + 1)); }
check() { local what=$1; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
web() { curl -sS --max-time 15 --cacert "$ROOT_CA" --resolve "$DOMAIN:443:127.0.0.1" --resolve "$DOMAIN:80:127.0.0.1" "$@"; }

for c in imap-mail-mcp imap-mail-mcp-caddy; do
  check "$c healthy" test "$(docker inspect --format '{{.State.Health.Status}}' "$c")" = healthy
  check "$c restart policy unless-stopped" \
    test "$(docker inspect --format '{{.HostConfig.RestartPolicy.Name}}' "$c")" = unless-stopped
  read -r mem swap cpus pids < <(docker inspect --format \
    '{{.HostConfig.Memory}} {{.HostConfig.MemorySwap}} {{.HostConfig.NanoCpus}} {{.HostConfig.PidsLimit}}' "$c")
  check "$c limits: memory $((mem / 1048576)) MB, no swap, cpus $cpus, pids $pids" \
    test "$mem" -gt 0 -a "$swap" = "$mem" -a "$cpus" -gt 0 -a "$pids" -gt 0
done

check "connector listens on loopback only" \
  test "$(ss -ltnH 'sport = :8765' | awk '{print $4}' | sort -u | tr '\n' ' ')" = "127.0.0.1:8765 "
check "HTTPS certificate valid for $DOMAIN, /health 200" \
  test "$(web -o /dev/null -w '%{http_code}' "https://$DOMAIN/health")" = 200
check "HTTP redirects to HTTPS" \
  test "$(web -o /dev/null -w '%{http_code} %{redirect_url}' "http://$DOMAIN/mcp")" = "308 https://$DOMAIN/mcp"

headers=$(web -o /dev/null -D - -X POST -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' "https://$DOMAIN/mcp")
check "/mcp without a token answers 401" grep -q '^HTTP/[0-9.]* 401' <<< "$headers"
check "/mcp names its protected resource metadata" grep -qi "^www-authenticate: Bearer.*resource_metadata=\"https://$DOMAIN/" <<< "$headers"

# Claude's path to the sign-in page: metadata, dynamic client registration, /authorize with PKCE.
metadata=$(web "https://$DOMAIN/.well-known/oauth-authorization-server")
registration=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["registration_endpoint"])' <<< "$metadata")
check "OAuth metadata names https://$DOMAIN/register" test "$registration" = "https://$DOMAIN/register"
client_id=$(web -H 'Content-Type: application/json' --data \
  '{"client_name":"e2e","redirect_uris":["https://claude.ai/api/mcp/auth_callback"],"grant_types":["authorization_code","refresh_token"],"response_types":["code"],"token_endpoint_auth_method":"none"}' \
  "$registration" | python3 -c 'import json,sys; print(json.load(sys.stdin)["client_id"])')
check "client registered" test -n "$client_id"
challenge=$(python3 -c 'import base64,hashlib,secrets; v=secrets.token_urlsafe(48); print(base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode())')
query=$(python3 - "$client_id" "$challenge" "https://$DOMAIN/mcp" <<'PY'
import sys, urllib.parse
client_id, challenge, resource = sys.argv[1:]
print(urllib.parse.urlencode({"response_type": "code", "client_id": client_id,
    "redirect_uri": "https://claude.ai/api/mcp/auth_callback", "code_challenge": challenge,
    "code_challenge_method": "S256", "state": "e2e", "resource": resource}))
PY
)
location=$(web -o /dev/null -w '%{redirect_url}' "https://$DOMAIN/authorize?$query")
check "/authorize sends the browser to the sign-in page" grep -q "^https://$DOMAIN/sign-in?request=" <<< "$location"
page=$(web -w '\n%{http_code}' "$location")
check "sign-in page loads (200)" test "$(tail -n 1 <<< "$page")" = 200
check "sign-in page has the mailbox form" grep -q '<form method="post" action="/sign-in"' <<< "$page"

ports=$(ufw status | awk '/ALLOW/ {print $1}' | sort -u | tr '\n' ' ')
check "ufw active, open: $ports" test "$(ufw status | head -n 1)" = "Status: active" -a "$ports" = "22/tcp 443/tcp 80/tcp "
check "env file readable by root only" test "$(stat -c '%a %U' /etc/imap-mail-mcp/env)" = "600 root"
check "remote mode in env" grep -q '^MAILMCP_MODE=remote$' /etc/imap-mail-mcp/env
check "connector log file written" test -s /var/log/imap-mail-mcp/connector.log
check "Caddy access log written" test -s /var/log/imap-mail-mcp/access.log
check "logrotate config valid" bash -c "logrotate -d /etc/logrotate.d/imap-mail-mcp > /dev/null 2>&1"
check "backup and watchdog timers enabled" systemctl is-enabled --quiet imap-mail-mcp-backup.timer imap-mail-mcp-watchdog.timer
check "unattended upgrades on" bash -c "apt-config dump | grep -q 'APT::Periodic::Unattended-Upgrade \"1\"'"
check "first-login hook removed from /root/.bashrc" bash -c "! grep -q 'setup.sh --first-login' /root/.bashrc"

echo
if [ "$failures" -gt 0 ]; then
  echo "$failures check(s) failed"
  exit 1
fi
echo "all checks passed"
