#!/bin/bash
# Server (root): nginx in front of the connector, from the installed image's deploy/nginx/. Idempotent.
#   ssh <server> 'sudo bash -s' < deploy/nginx.sh
# SITE defaults to MAILMCP_PUBLIC_URL from the env file.
# Writes the site's additional directives (/var/www/vhosts/system/$SITE/conf/vhost_nginx.conf, which the
# Plesk panel shows as "Additional nginx directives") and the rate-limit zone (/etc/nginx/conf.d/imap-mail-mcp.conf),
# checks them with nginx -t and reloads nginx (a reload keeps open connections, also of other sites). Then checks the
# site from the server's own public address, which is not Claude's: the API must answer 403 there. Anything wrong
# restores the previous files.
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

SITE=${SITE:-$(sed -n 's|^MAILMCP_PUBLIC_URL=https://||p' /etc/imap-mail-mcp/env 2>/dev/null)}
ZONE=/etc/nginx/conf.d/imap-mail-mcp.conf
UNIT=/etc/containers/systemd/imap-mail-mcp.container
say() { echo "==> $*"; }
fail() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || fail "run with sudo"
[ -n "$SITE" ] || fail "give the connector's address, e.g. SITE=mcp.example.com (default: MAILMCP_PUBLIC_URL in /etc/imap-mail-mcp/env)"
VHOST=/var/www/vhosts/system/$SITE/conf/vhost_nginx.conf
[ -d "$(dirname "$VHOST")" ] || fail "no site $SITE in Plesk: run deploy/plesk-site.sh first"
grep -q "include \"$VHOST\"" "$(dirname "$VHOST")/nginx.conf" || fail "Plesk does not include $VHOST in the site's configuration"
image=$(sed -n 's/^Image=//p' "$UNIT" 2>/dev/null)
[ -n "$image" ] || fail "run deploy/install.sh first"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
for file in vhost_nginx.conf imap-mail-mcp.conf; do
  podman run --rm --network none --entrypoint cat "$image" "/app/deploy/nginx/$file" > "$work/$file" \
    || fail "the image $image has no deploy/nginx/$file"
done

if cmp -s "$work/vhost_nginx.conf" "$VHOST" && cmp -s "$work/imap-mail-mcp.conf" "$ZONE"; then
  say "nginx directives unchanged"
else
  backup="/root/nginx-imap-mail-mcp-backup-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$backup"
  cp -p "$VHOST" "$backup/" 2>/dev/null || true
  cp -p "$ZONE" "$backup/" 2>/dev/null || true
  say "backup of the previous files → $backup"
  restore() {
    echo "Restoring the previous nginx directives ($backup)" >&2
    if [ -f "$backup/vhost_nginx.conf" ]; then cp -p "$backup/vhost_nginx.conf" "$VHOST"; else rm -f "$VHOST"; fi
    if [ -f "$backup/imap-mail-mcp.conf" ]; then cp -p "$backup/imap-mail-mcp.conf" "$ZONE"; else rm -f "$ZONE"; fi
    nginx -t >/dev/null 2>&1 && systemctl reload nginx
  }
  install -m 0644 -o root -g root "$work/imap-mail-mcp.conf" "$ZONE"
  install -m 0600 -o root -g nginx "$work/vhost_nginx.conf" "$VHOST"
  if ! nginx -t 2>"$work/nginx.err"; then
    cat "$work/nginx.err" >&2; restore; fail "nginx -t refused the configuration"
  fi
  systemctl reload nginx
  sleep 2
fi

say "check from the server's address (not a Claude address)"
code() { curl -s -o /dev/null -w '%{http_code}' --max-time 10 -X "$1" "https://$SITE$2"; }
failed=0
expect() {
  local want=$1 method=$2 path=$3 got
  got=$(code "$method" "$path")
  if [ "$got" = "$want" ]; then echo "OK    $method $path → $got"; else echo "ERROR $method $path → $got (expected $want)"; failed=1; fi
}
expect 403 POST /mcp
expect 403 POST /token
expect 403 POST /register
# The sign-in screen without a request answers 400 from the connector, which has nothing at /.
expect 400 GET /sign-in
expect 200 GET /.well-known/oauth-protected-resource/mcp
expect 200 GET /.well-known/oauth-authorization-server
expect 404 GET /health
expect 404 GET /plesk-stat/webstat/
expect 404 GET /.env
curl -sI --max-time 10 "https://$SITE/" | grep -i '^strict-transport-security:' >/dev/null \
  && echo "OK    HSTS header" || { echo "ERROR no HSTS header"; failed=1; }
if [ $failed != 0 ]; then
  [ -n "${backup:-}" ] && restore
  fail "the site does not answer as it should"
fi
say "OK: the connector's API answers only Claude's servers, the sign-in pages answer browsers, everything else 404"
