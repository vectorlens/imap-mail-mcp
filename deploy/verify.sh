#!/bin/bash
# Server (root): checks the deployment without changing anything and without reading any mail.
#   ssh <server> 'sudo TEST_MAILBOX=office@example.com bash -s' < deploy/verify.sh
# TEST_MAILBOX is any mailbox of the domain: the master user only logs in to it and out again. SITE defaults to
# MAILMCP_PUBLIC_URL from the env file.
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
# Checks are pipelines ending in `grep -q`; with pipefail (left set by a script piped in before this one) an early
# grep exit would read as a failure.
set +e +o pipefail
UNIT=/etc/containers/systemd/imap-mail-mcp.container
ENV=/etc/imap-mail-mcp/env
SITE=${SITE:-$(sed -n 's|^MAILMCP_PUBLIC_URL=https://||p' "$ENV" 2>/dev/null)}
SITE=${SITE:?give the connector's address, e.g. SITE=mcp.example.com}
URL=${URL:-https://$SITE}
TEST_MAILBOX=${TEST_MAILBOX:?give a mailbox for the master user sign-in test, e.g. TEST_MAILBOX=office@example.com}
failed=0
check() {
  local label=$1; shift
  if "$@" >/dev/null 2>&1; then echo "OK    $label"; else echo "ERROR $label"; failed=1; fi
}

echo "      image: $(sed -n 's/^Image=//p' "$UNIT" 2>/dev/null)"
check "service imap-mail-mcp runs" systemctl is-active --quiet imap-mail-mcp
check "the container runs as imap-mail-mcp" pgrep -u imap-mail-mcp -f "imap-mail-mcp serve"
check "the service answers locally" curl -fsS --max-time 5 http://127.0.0.1:8765/health
check "the access file is valid" /usr/sbin/imap-mail-mcp check </dev/null
check "the service sees Plesk's mailbox list" sudo -u imap-mail-mcp test -r /var/lib/plesk/mail/userdb/userdb.db
check "Dovecot: master user file" test -f /etc/dovecot/conf.d/60-imap-mail-mcp.conf
check "Dovecot: configuration valid" doveconf -n

master_user=$(sed -n 's/^MAILMCP_MASTER_USER=//p' "$ENV" 2>/dev/null)
master_password=$(sed -n 's/^MAILMCP_MASTER_PASSWORD=//p' "$ENV" 2>/dev/null)
public_ip=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1)}')
master_login() {
  printf 'a LOGIN "%s*%s" "%s"\r\nb LOGOUT\r\n' "$TEST_MAILBOX" "$master_user" "$master_password" \
    | timeout 15 bash -c "exec 3<>/dev/tcp/$1/143; cat >&3; cat <&3" | grep -q "^a $2"
}
check "Dovecot: the master user opens $TEST_MAILBOX from 127.0.0.1 (LOGIN/LOGOUT only)" master_login 127.0.0.1 OK
check "Dovecot: the master user is refused from the public address $public_ip" master_login "$public_ip" 'NO \[AUTHENTICATIONFAILED\]'
check "fail2ban: failed sign-ins to the connector ban the address (jail imap-mail-mcp)" fail2ban-client status imap-mail-mcp
check "the container does not see the secrets file" podman exec imap-mail-mcp sh -c '[ ! -s /etc/imap-mail-mcp/env ]'
check "the service's memory is closed to other processes in the container" bash -c '! podman exec imap-mail-mcp cat /proc/1/environ'

check "HTTPS: $URL has a valid certificate" curl -fsS --max-time 10 "$URL/.well-known/oauth-protected-resource/mcp"
check "HTTPS: OAuth resource metadata" bash -c "curl -fsS --max-time 10 '$URL/.well-known/oauth-protected-resource/mcp' | grep -q '\"resource\": *\"$URL/mcp\"'"
check "HTTPS: authorization server metadata" bash -c "curl -fsS --max-time 10 '$URL/.well-known/oauth-authorization-server' | grep -q client_id_metadata_document_supported"
for path in /mcp /token /register /revoke; do
  check "HTTPS: $path from outside Claude's addresses gives 403" bash -c "[ \"\$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 -X POST '$URL$path')\" = 403 ]"
done
check "HTTPS: the approval link reaches the connector" bash -c "[ \"\$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 '$URL/approve')\" = 400 ]"
check "HTTPS: /health from outside gives 404" bash -c "[ \"\$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 '$URL/health')\" = 404 ]"
check "HTTPS: HSTS header" bash -c "curl -sI --max-time 10 '$URL/' | grep -qi '^strict-transport-security:'"
check "HTTPS: / shows nothing (404)" bash -c "[ \"\$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 '$URL/')\" = 404 ]"
check "HTTP redirects to HTTPS" bash -c "curl -s -o /dev/null -w '%{http_code}' 'http://$SITE/' | grep -qE '^30[18]$'"

echo
journalctl -u imap-mail-mcp --since "-1h" --no-pager -p warning | tail -5
[ $failed = 0 ] && echo "Everything works." || { echo "There are errors (above)."; exit 1; }
