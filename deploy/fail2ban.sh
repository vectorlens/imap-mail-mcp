#!/bin/bash
# Server (root): fail2ban for the connector's sign-in page, like Plesk's jails for IMAP and SMTP. Idempotent.
#   ssh <server> 'sudo bash -s' < deploy/fail2ban.sh
# SITE defaults to MAILMCP_PUBLIC_URL from the env file.
# Wrong passwords and refused accounts on https://$SITE/sign-in (401, or 429 once the connector's own limit
# is hit) count like failed IMAP logins: Plesk's [DEFAULT] (5 in 10 minutes) bans the address for its ban time from
# the site and from every mail login port, and recidive bans repeat offenders on all ports for a week. Dovecot never
# sees these addresses (the connector checks passwords from 127.0.0.1), so plesk-dovecot cannot ban them.
# Files: /etc/fail2ban/filter.d/imap-mail-mcp.conf and /etc/fail2ban/jail.d/imap-mail-mcp.local (Plesk rewrites only its
# own plesk.conf and jail.local).
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

SITE=${SITE:-$(sed -n 's|^MAILMCP_PUBLIC_URL=https://||p' /etc/imap-mail-mcp/env 2>/dev/null)}
FILTER=/etc/fail2ban/filter.d/imap-mail-mcp.conf
JAIL=/etc/fail2ban/jail.d/imap-mail-mcp.local
say() { echo "==> $*"; }
fail() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || fail "run with sudo"
[ -n "$SITE" ] || fail "give the connector's address, e.g. SITE=mcp.example.com (default: MAILMCP_PUBLIC_URL in /etc/imap-mail-mcp/env)"
LOG=/var/www/vhosts/system/$SITE/logs/proxy_access_ssl_log
systemctl is-active --quiet fail2ban || fail "fail2ban is not running"
[ -f "$LOG" ] || fail "the site's log $LOG is missing"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

cat > "$work/filter.conf" <<'FILTER'
# IMAP Mail MCP: a refused sign-in on /sign-in in nginx's log of the site (deploy/fail2ban.sh).
# 401: wrong password or an account without access; 429: the connector's own limit already hit.
[Definition]
# fail2ban cuts the time stamp out of the line before matching, hence ".*" over where it was.
failregex = ^<HOST> -.*"POST /sign-in(?:\?\S*)? HTTP/[\d.]+" (?:401|429) 
ignoreregex =
FILTER

cat > "$work/jail.local" <<JAIL
# IMAP Mail MCP: see deploy/fail2ban.sh. Retries, find time and ban time come from Plesk's [DEFAULT].
[imap-mail-mcp]
enabled  = true
filter   = imap-mail-mcp
logpath  = $LOG
action   = iptables-multiport[name="imap-mail-mcp", port="80,443,143,993,110,995,4190,25,465,587", protocol="tcp"]
JAIL

say "filter on sample lines (test addresses)"
cat > "$work/sample.log" <<'SAMPLE'
192.0.2.10 - - [03/Dec/2026:10:00:01 +0100] "POST /sign-in HTTP/2.0" 401 4321 "https://mcp.example.com/sign-in?request=x" "Mozilla/5.0"
192.0.2.10 - - [03/Dec/2026:10:00:05 +0100] "POST /sign-in HTTP/1.1" 429 4321 "-" "curl/8.7.1"
192.0.2.11 - - [03/Dec/2026:10:00:09 +0100] "POST /sign-in HTTP/2.0" 303 0 "-" "Mozilla/5.0"
192.0.2.12 - - [03/Dec/2026:10:00:10 +0100] "POST /mcp HTTP/2.0" 401 50 "-" "python-httpx/0.28.1"
192.0.2.13 - - [03/Dec/2026:10:00:11 +0100] "GET /sign-in?request=x HTTP/2.0" 401 50 "-" "Mozilla/5.0"
SAMPLE
matched=$(fail2ban-regex "$work/sample.log" "$work/filter.conf" | sed -n 's/^Lines: .*, \([0-9]*\) matched.*/\1/p')
[ "$matched" = 2 ] || fail "the filter matched $matched of the 2 expected lines"
echo "OK    2 of 5 lines (401 and 429 on POST /sign-in), the rest skipped"
echo "      in the site's current log: $(fail2ban-regex "$LOG" "$work/filter.conf" | sed -n 's/^Lines: \(.*\)$/\1/p')"

if cmp -s "$work/filter.conf" "$FILTER" && cmp -s "$work/jail.local" "$JAIL" \
  && fail2ban-client status imap-mail-mcp >/dev/null 2>&1; then
  say "fail2ban: imap-mail-mcp unchanged"
else
  had_filter=no; had_jail=no
  [ -f "$FILTER" ] && cp -p "$FILTER" "$work/filter.old" && had_filter=yes
  [ -f "$JAIL" ] && cp -p "$JAIL" "$work/jail.old" && had_jail=yes
  install -m 0640 -o root -g root "$work/filter.conf" "$FILTER"
  install -m 0644 -o root -g root "$work/jail.local" "$JAIL"
  # A full reload keeps every current ban (fail2ban's database) and starts the new jail.
  if ! fail2ban-client -t >/dev/null 2>"$work/test.err" || ! fail2ban-client reload >/dev/null 2>"$work/reload.err"; then
    cat "$work/test.err" "$work/reload.err" >&2
    if [ $had_filter = yes ]; then cp -p "$work/filter.old" "$FILTER"; else rm -f "$FILTER"; fi
    if [ $had_jail = yes ]; then cp -p "$work/jail.old" "$JAIL"; else rm -f "$JAIL"; fi
    fail2ban-client reload >/dev/null 2>&1 || true
    fail "fail2ban refused the configuration; the previous one is restored"
  fi
  sleep 2
fi

say "check"
fail2ban-client status imap-mail-mcp | sed -n 's/^.*\(Currently failed\|Total failed\|Currently banned\|File list\):/  \1:/p'
# A ban and an unban of a documentation address (TEST-NET-1): the action reaches iptables.
fail2ban-client set imap-mail-mcp banip 192.0.2.10 >/dev/null
sleep 1
iptables -S | grep -- '-A f2b-imap-mail-mcp -s 192.0.2.10/32 -j REJECT' >/dev/null \
  && echo "OK    an address ban reaches iptables (chain f2b-imap-mail-mcp)" || { fail2ban-client set imap-mail-mcp unbanip 192.0.2.10 >/dev/null; fail "the ban did not reach iptables"; }
fail2ban-client set imap-mail-mcp unbanip 192.0.2.10 >/dev/null
sleep 1
iptables -S | grep -- '-s 192.0.2.10/32' >/dev/null && fail "the test address stayed in iptables" || echo "OK    test address removed"
echo "      ports: $(iptables -S INPUT | grep f2b-imap-mail-mcp | sed 's/.*--dports \([^ ]*\).*/\1/')"
fail2ban-client status | sed -n 's/.*Jail list:\s*/  jails: /p'
say "OK: failed sign-ins to the connector ban the address like failed mail logins"
