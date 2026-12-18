#!/bin/bash
# Sets up IMAP Mail MCP on this droplet: the connector's address, the mail domains that may sign in and the time
# zone; then HTTPS, secrets and the running stack. Safe to run again: it keeps the secret key and connections and
# only applies what changed.
#
#   imap-mail-mcp-setup                    asks (runs by itself on the first SSH login as root)
#   imap-mail-mcp-setup --non-interactive  takes the answers from the environment, e.g. from user data:
#       CONNECTOR_DOMAIN=mcp.example.com   the connector's address; its A record must point to this droplet
#       MAIL_DOMAINS=example.com,example.org  mail domains whose mailboxes may sign in
#       TIME_ZONE=Europe/Warsaw            for dates the connector shows (default UTC)
#       DNS_WAIT_SECONDS=3600              how long to wait for the A record
#       SKIP_DNS_CHECK=1                   start without checking the A record (e.g. behind a proxy)
#   TLS_MODE=letsencrypt (default) | staging (Let's Encrypt's staging CA) | internal (Caddy's own CA, for tests; no
#   DNS check) works in both modes.
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
# shellcheck source=lib.sh
. /opt/imap-mail-mcp/lib.sh

HOOK="/opt/imap-mail-mcp/setup.sh --first-login"
MARKER=$CONF/configured
NOBODY=65534

mode=interactive
case ${1:-} in
  "") ;;
  --non-interactive) mode=auto ;;
  --first-login) mode=first-login ;;
  -h | --help)
    sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'
    exit 0
    ;;
  *) fail "unknown option $1 (see --help)" ;;
esac
[ "$(id -u)" = 0 ] || fail "run as root"

remove_login_hook() { sed -i "\|$HOOK|d" /root/.bashrc 2>/dev/null || true; }

exec 9> /run/imap-mail-mcp-setup.lock
if ! flock -n 9; then
  [ "$mode" = first-login ] || fail "another setup is running (journalctl -u imap-mail-mcp-setup shows a user data one)"
  echo "IMAP Mail MCP is being set up from user data. Follow it: journalctl -fu imap-mail-mcp-setup"
  exit 0
fi

if [ "$mode" = first-login ]; then
  if [ -f "$MARKER" ]; then
    remove_login_hook
    say "IMAP Mail MCP is set up."
    print_connect "$(public_url)/mcp"
    exit 0
  fi
  cat <<'EOF'

IMAP Mail MCP: your own mail connector for Claude and ChatGPT
-------------------------------------------------------------
People sign in with their mailbox address and its password at your mail provider; mail goes straight between this
droplet and the provider. Three questions, then the connector starts. Ctrl-C stops; it asks again at the next login.

EOF
  mode=interactive
fi

# --- answers -------------------------------------------------------------------------------------------------------

valid_domain() { [[ $1 =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$ ]]; }

# "Example.com, @example.org" -> "example.com,example.org"; empty when any part is not a domain.
normalize_domains() {
  local list item out=()
  list=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -d ' ')
  IFS=, read -r -a items <<< "$list"
  for item in "${items[@]}"; do
    item=${item#@}
    [ -n "$item" ] || continue
    valid_domain "$item" || return 0
    out+=("$item")
  done
  if [ "${#out[@]}" -gt 0 ]; then (IFS=,; printf '%s' "${out[*]}"); fi
}

valid_tz() { [[ $1 =~ ^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$ ]] && [ -f "/usr/share/zoneinfo/$1" ]; }

ask() {
  local prompt=$1 default=$2 answer
  read -r -p "$prompt${default:+ [$default]}: " answer < /dev/tty
  printf '%s' "${answer:-$default}"
}

current_url=$(public_url)
default_domain=${CONNECTOR_DOMAIN:-${current_url#https://}}
default_mail=${MAIL_DOMAINS:-$(get_kv "$ENV_FILE" MAILMCP_REMOTE_DOMAINS)}
default_tz=${TIME_ZONE:-$(get_kv "$ENV_FILE" MAILMCP_TIMEZONE)}
default_tz=${default_tz:-UTC}
tls_mode=${TLS_MODE:-$(get_kv "$STACK_FILE" TLS_MODE)}
tls_mode=${tls_mode:-letsencrypt}
case $tls_mode in letsencrypt | staging | internal) ;; *) fail "TLS_MODE must be letsencrypt, staging or internal" ;; esac

if [ "$mode" = interactive ]; then
  while true; do
    domain=$(ask "1/3 Connector address, e.g. mcp.example.com" "$default_domain" | tr '[:upper:]' '[:lower:]')
    valid_domain "$domain" && break
    echo "   Enter a host name such as mcp.example.com (no https://, no path)."
  done
  while true; do
    mail_domains=$(normalize_domains "$(ask "2/3 Mail domains that may sign in, comma-separated, e.g. example.com" "$default_mail")")
    [ -n "$mail_domains" ] && break
    echo "   Enter one or more domains, e.g. example.com or example.com,example.org."
  done
  while true; do
    time_zone=$(ask "3/3 Time zone, e.g. Europe/Warsaw or America/New_York" "$default_tz")
    valid_tz "$time_zone" && break
    echo "   Not a known time zone; the list: timedatectl list-timezones"
  done
else
  domain=$(printf '%s' "$default_domain" | tr '[:upper:]' '[:lower:]')
  valid_domain "$domain" || fail "set CONNECTOR_DOMAIN to the connector's host name, e.g. mcp.example.com"
  mail_domains=$(normalize_domains "$default_mail")
  [ -n "$mail_domains" ] || fail "set MAIL_DOMAINS to the mail domains that may sign in, e.g. example.com"
  valid_tz "$default_tz" || fail "TIME_ZONE '$default_tz' is not a known time zone (timedatectl list-timezones)"
  time_zone=$default_tz
fi

# --- DNS -----------------------------------------------------------------------------------------------------------

droplet_ipv4() {
  curl -fsS --max-time 2 http://169.254.169.254/metadata/v1/interfaces/public/0/ipv4/address 2>/dev/null ||
    ip -4 route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p'
}

a_records() {
  resolvectl flush-caches > /dev/null 2>&1 || true
  getent ahostsv4 "$1" | awk '{print $1}' | sort -u | tr '\n' ' ' | sed 's/ $//'
}

wait_for_dns() {
  local ip found answer deadline
  ip=$(droplet_ipv4)
  [ -n "$ip" ] || fail "cannot tell this droplet's public IPv4 address"
  deadline=$(($(date +%s) + ${DNS_WAIT_SECONDS:-3600}))
  while true; do
    found=$(a_records "$domain")
    if [ "$found" = "$ip" ]; then
      say "DNS: $domain points to this droplet ($ip)"
      return 0
    fi
    echo "DNS: $domain points to ${found:-nothing yet}; it must point to $ip only."
    if [ "$mode" = interactive ]; then
      echo "   At your DNS provider, set an A record: $domain -> $ip (and no other A records for it)."
      answer=""
      read -r -t 20 -p "   Checking again in 20 s. Enter checks now; 'skip' continues without the check: " answer < /dev/tty || echo
      [ "$answer" = skip ] && return 0
    else
      [ "$(date +%s)" -lt "$deadline" ] || fail "$domain still does not point to $ip; run imap-mail-mcp-setup after fixing DNS"
      sleep 15
    fi
  done
}

if [ "$tls_mode" = internal ] || [ "${SKIP_DNS_CHECK:-0}" = 1 ]; then
  say "DNS check skipped"
else
  wait_for_dns
fi

# --- configuration -------------------------------------------------------------------------------------------------

say "configuration in $CONF"
install -d -m 0700 "$CONF" /var/backups/imap-mail-mcp
install -d -m 0700 -o "$NOBODY" -g "$NOBODY" /var/lib/imap-mail-mcp
install -d -m 0755 "$LOG_DIR"
[ -f "$LOG_DIR/connector.log" ] || install -m 0640 -o "$NOBODY" -g "$NOBODY" /dev/null "$LOG_DIR/connector.log"

[ -f "$ENV_FILE" ] || install -m 0600 /dev/null "$ENV_FILE"
if [ -z "$(get_kv "$ENV_FILE" MAILMCP_SECRET_KEY)" ]; then
  set_kv "$ENV_FILE" MAILMCP_SECRET_KEY "$(openssl rand -hex 32)"
  say "secret key generated (not shown)"
fi
set_kv "$ENV_FILE" MAILMCP_MODE remote
set_kv "$ENV_FILE" MAILMCP_PUBLIC_URL "https://$domain"
set_kv "$ENV_FILE" MAILMCP_REMOTE_DOMAINS "$mail_domains"
set_kv "$ENV_FILE" MAILMCP_TIMEZONE "$time_zone"
set_kv "$ENV_FILE" MAILMCP_STATE_DIR /var/lib/imap-mail-mcp
[ -n "$(get_kv "$ENV_FILE" MAILMCP_REDIRECT_HOSTS)" ] ||
  set_kv "$ENV_FILE" MAILMCP_REDIRECT_HOSTS claude.ai,claude.com,chatgpt.com
set_kv "$ENV_FILE" HOST 127.0.0.1
set_kv "$ENV_FILE" PORT 8765
set_kv "$ENV_FILE" FORWARDED_ALLOW_IPS 127.0.0.1

# The connector gets about half the droplet's memory, at most 1 GB; Caddy 128 MB; the rest stays with the system.
mem_mb=$(awk '/^MemTotal:/ {print int($2 / 1024)}' /proc/meminfo)
connector_mb=$((mem_mb * 55 / 100))
[ "$connector_mb" -le 1024 ] || connector_mb=1024
[ "$connector_mb" -ge 256 ] || connector_mb=256
version=$(get_kv "$STACK_FILE" CONNECTOR_VERSION)
[ -f "$STACK_FILE" ] || install -m 0600 /dev/null "$STACK_FILE"
set_kv "$STACK_FILE" CONNECTOR_IMAGE "$CONNECTOR_IMAGE"
set_kv "$STACK_FILE" CONNECTOR_VERSION "${version:-$(cat "$OPT/VERSION")}"
set_kv "$STACK_FILE" CONNECTOR_MEMORY "${connector_mb}m"
set_kv "$STACK_FILE" CONNECTOR_CPUS "$(nproc)"
set_kv "$STACK_FILE" TLS_MODE "$tls_mode"

global_tls="" site_tls=""
case $tls_mode in
  staging) global_tls="	acme_ca https://acme-staging-v02.api.letsencrypt.org/directory" ;;
  internal) site_tls="	tls internal" ;;
esac
# Written in place: the file is bind-mounted into Caddy, which keeps seeing the old file if it is replaced.
[ -f "$CADDYFILE" ] || install -m 0644 /dev/null "$CADDYFILE"
cat > "$CADDYFILE" <<EOF
# Written by imap-mail-mcp-setup; changes here are overwritten when it runs again.
{
	admin localhost:2019
	servers {
		protocols h1 h2
	}
	log {
		output file $LOG_DIR/caddy.log {
			roll_disabled
		}
		format json
	}
$global_tls
}

$domain {
$site_tls
	log {
		output file $LOG_DIR/access.log {
			roll_disabled
		}
		format json
	}
	header Strict-Transport-Security "max-age=31536000"
	reverse_proxy 127.0.0.1:8765 {
		flush_interval -1
		transport http {
			dial_timeout 5s
		}
	}
}
EOF

# --- start ---------------------------------------------------------------------------------------------------------

say "starting the connector ($(get_kv "$STACK_FILE" CONNECTOR_VERSION)) and Caddy"
systemctl is-active --quiet docker || systemctl start docker
compose config --quiet
compose up -d --remove-orphans
if ! wait_healthy "$CONTAINER" 120; then
  tail -n 30 "$LOG_DIR/connector.log" >&2 || true
  fail "the connector does not answer; its log: $LOG_DIR/connector.log"
fi
wait_healthy imap-mail-mcp-caddy 60 || fail "Caddy does not start; its log: $LOG_DIR/caddy.log"
docker exec imap-mail-mcp-caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile > /dev/null 2>&1 ||
  fail "Caddy refused the configuration; its log: $LOG_DIR/caddy.log"

say "HTTPS for $domain ($tls_mode)"
curl_tls=()
[ "$tls_mode" = letsencrypt ] || curl_tls=(--insecure)
https_ok=0
for _ in $(seq 1 36); do
  code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 --resolve "$domain:443:127.0.0.1" \
    ${curl_tls[@]+"${curl_tls[@]}"} "https://$domain/health" 2> /dev/null || true)
  if [ "$code" = 200 ]; then
    https_ok=1
    break
  fi
  sleep 5
done

touch "$MARKER"
remove_login_hook
if [ "$https_ok" = 1 ]; then
  say "IMAP Mail MCP is running at https://$domain"
else
  warn "no certificate for $domain yet; Caddy keeps trying (log: $LOG_DIR/caddy.log). Ports 80 and 443 must be open to the internet."
fi
print_connect "https://$domain/mcp"
cat <<EOF

Mail domains that may sign in: $mail_domains. Time zone: $time_zone.
Change them: imap-mail-mcp-setup. New version: imap-mail-mcp-update. Connections: imap-mail-mcp connections.
Logs: $LOG_DIR (14 days). Database backups: /var/backups/imap-mail-mcp (7 days, on this droplet only).
EOF
