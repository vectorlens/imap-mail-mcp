#!/bin/bash
# Server (root): the one Dovecot change, a master user for the connector, which logs in only from the server itself
# (127.0.0.1, ::1). Idempotent.
#   ssh <server> 'sudo TEST_MAILBOX=office@example.com bash -s' < deploy/dovecot-master.sh
# TEST_MAILBOX is any mailbox of the domain: the master user only logs in to it and out again.
# Adds /etc/dovecot/conf.d/60-imap-mail-mcp.conf (prefix 60 is outside Plesk's reserved 10-20 and 90-95, so Plesk
# updates leave it alone) and /etc/dovecot/imap-mail-mcp-master.passwd (root only; allow_nets limits where the master
# user may log in from). Dovecot rereads the passwd file by itself; only a new or changed .conf needs a reload, and
# Dovecot 2.4 drops open IMAP sessions on reload (mail clients reconnect by themselves within minutes). Backs up
# /etc/dovecot first and rolls back if a check fails.
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

CONF=/etc/dovecot/conf.d/60-imap-mail-mcp.conf
PASSWD=/etc/dovecot/imap-mail-mcp-master.passwd
ENV=/etc/imap-mail-mcp/env
UNIT=/etc/containers/systemd/imap-mail-mcp.container
TEST_MAILBOX=${TEST_MAILBOX:?give a mailbox for the master user sign-in test, e.g. TEST_MAILBOX=office@example.com}
ALLOW_NETS=${ALLOW_NETS:-127.0.0.1/32,::1/128}
say() { echo "==> $*"; }
fail() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || fail "run with sudo"
[ -f "$ENV" ] || fail "run deploy/install.sh first (it creates the master user's password in $ENV)"
image=$(sed -n 's/^Image=//p' "$UNIT" 2>/dev/null)
[ -n "$image" ] || fail "run deploy/install.sh first (the connector's image carries the Dovecot configuration file)"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
master_user=$(sed -n 's/^MAILMCP_MASTER_USER=//p' "$ENV")
master_password=$(sed -n 's/^MAILMCP_MASTER_PASSWORD=//p' "$ENV")
[ -n "$master_user" ] && [ -n "$master_password" ] || fail "MAILMCP_MASTER_USER/MAILMCP_MASTER_PASSWORD missing in $ENV"
# The server's own public address: a login from it is a login that did not come over loopback.
public_ip=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1)}')
[ -n "$public_ip" ] || fail "cannot find the server's public address"

# LOGIN and LOGOUT only, never a mailbox command; prints Dovecot's answer to LOGIN.
master_login() {
  printf 'a LOGIN "%s*%s" "%s"\r\nb LOGOUT\r\n' "$TEST_MAILBOX" "$master_user" "$master_password" \
    | timeout 15 bash -c "exec 3<>/dev/tcp/$1/143; cat >&3; cat <&3" | grep '^a ' || true
}

backup="/root/dovecot-backup-$(date +%Y%m%d-%H%M%S).tar.gz"
say "backup of /etc/dovecot → $backup"
tar -czf "$backup" -C /etc dovecot

podman run --rm --network none --entrypoint cat "$image" /app/deploy/dovecot/60-imap-mail-mcp.conf > "$work/60-imap-mail-mcp.conf"
reload=no
cmp -s "$work/60-imap-mail-mcp.conf" "$CONF" || reload=yes

rollback() {
  echo "Rolling back the Dovecot change (backup: $backup)" >&2
  rm -rf "$work/restore" && mkdir "$work/restore" && tar -xzf "$backup" -C "$work/restore"
  for file in "$CONF" "$PASSWD"; do
    if [ -e "$work/restore${file#/etc}" ]; then cp -p "$work/restore${file#/etc}" "$file"; else rm -f "$file"; fi
  done
  if [ "$reload" = yes ] && doveconf -n >/dev/null 2>&1; then systemctl reload dovecot; fi
}

say "master user file (sign-in only from: $ALLOW_NETS)"
umask 077
# The hash is made from stdin, so the password never appears in a process list. Fields: user, password, uid, gid,
# gecos, home, shell, extra fields.
hash=$(printf '%s' "$master_password" | openssl passwd -6 -stdin)
printf '%s:{SHA512-CRYPT}%s::::::allow_nets=%s\n' "$master_user" "$hash" "$ALLOW_NETS" > "$PASSWD.new"
chown root:root "$PASSWD.new" && chmod 0600 "$PASSWD.new" && mv "$PASSWD.new" "$PASSWD"

if [ "$reload" = yes ]; then
  say "configuration $CONF"
  install -m 0644 -o root -g root "$work/60-imap-mail-mcp.conf" "$CONF"
  if ! doveconf -n >/dev/null 2>"$work/doveconf.err"; then
    cat "$work/doveconf.err" >&2; rollback; fail "doveconf refused the configuration"
  fi
  systemctl reload dovecot
  say "Dovecot reloaded: open IMAP sessions dropped, mail clients reconnect by themselves"
else
  say "configuration $CONF unchanged: no reload, IMAP sessions stay"
fi
# Dovecot checks the passwd file's time stamp at most once a second.
sleep 2

say "master user from 127.0.0.1 to $TEST_MAILBOX (LOGIN and LOGOUT only, no mail read)"
answer=$(master_login 127.0.0.1)
if ! grep -q '^a OK' <<<"$answer"; then
  echo "$answer" >&2; rollback; fail "the master user does not work locally"
fi
say "the master user from the public address $public_ip must be refused"
answer=$(master_login "$public_ip")
grep -q '^a NO \[AUTHENTICATIONFAILED\]' <<<"$answer" || fail "the master user works from outside the server ($public_ip): ${answer:-no answer}"
say "OK: the connector opens mailboxes from the server, and the master user does not work from outside"
