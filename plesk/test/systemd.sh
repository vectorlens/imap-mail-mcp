#!/bin/bash
# The extension's root side on a server with systemd, Dovecot 2.4 and Postfix as in Plesk (the sandbox's rehearsal
# image, sandbox/rehearsal): install, the Dovecot master user, the hardened service, Claude's sign-in and MCP calls,
# the access file and license key commands, an upgrade, and uninstall leaving nothing behind.
# Plesk itself (sites, nginx, the page) is tested in plesk/test/plesk.sh.
#
#   plesk/build/package.sh && plesk/test/systemd.sh [dist/plesk/imap-mail-mcp-<version>-<release>.zip]
#
# The container is not privileged: systemd gets its own cgroup namespace and CAP_SYS_ADMIN for the unit's sandboxing.
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
zip_file=${1:-$(ls -t "$root"/dist/plesk/imap-mail-mcp-*.zip | head -1)}
name=imap-mail-mcp-plesk-systemd
image=imap-mail-mcp-rehearsal
C=/opt/psa/admin/sbin/modules/imap-mail-mcp/connector

step() { printf '\n--- %s\n' "$*"; }
in_box() { docker exec "$name" bash -c "$1"; }

docker image inspect imap-mail-mcp-sandbox-mail >/dev/null 2>&1 || docker compose -f "$root/sandbox/docker-compose.yml" build mail
docker build -q --platform linux/amd64 -t "$image" "$root/sandbox/rehearsal" >/dev/null
docker rm -f "$name" >/dev/null 2>&1 || true
docker run -d --name "$name" --platform linux/amd64 --cgroupns=private --cap-add SYS_ADMIN \
  --security-opt apparmor=unconfined --tmpfs /run --tmpfs /tmp \
  -v "$root/sandbox/mail/seed:/seed:ro" --entrypoint bash "$image" \
  -c 'mount -o remount,rw /sys/fs/cgroup && exec /usr/sbin/init' >/dev/null
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT
for _ in $(seq 1 60); do
  state=$(in_box 'systemctl is-system-running 2>/dev/null' || true)
  [ "$state" = running ] || [ "$state" = degraded ] && break
  sleep 1
done
in_box 'python3 /seed/seed.py reset --rebuild >/dev/null'

step "the extension's files where Plesk puts them"
work=$(mktemp -d)
unzip -q "$zip_file" -d "$work"
in_box 'mkdir -p /opt/psa/admin/plib/modules /opt/psa/admin/sbin/modules/imap-mail-mcp'
docker cp "$work/plib" "$name:/opt/psa/admin/plib/modules/imap-mail-mcp"
docker cp "$work/sbin/connector" "$name:$C"
rm -rf "$work"

step install
in_box "$C install"
if [ "$(uname -m)" = arm64 ] || [ "$(uname -m)" = aarch64 ]; then
  # x86 emulation (Rosetta) reads /proc/sys/vm/mmap_min_addr, which ProcSubset=pid hides; a real server needs nothing.
  in_box 'mkdir -p /etc/systemd/system/imap-mail-mcp.service.d && printf "[Service]\nProcSubset=all\n" > /etc/systemd/system/imap-mail-mcp.service.d/emulation.conf'
fi

step "Dovecot master user"
in_box "$C dovecot"

step "start (what setup does after the site exists)"
in_box "sed -i '/^MAILMCP_PUBLIC_URL=/d' /etc/imap-mail-mcp/env && echo MAILMCP_PUBLIC_URL=https://mcp.example.com >> /etc/imap-mail-mcp/env"
in_box "$C start"
in_box 'systemctl show imap-mail-mcp -p User -p MemoryMax -p CPUQuotaPerSecUSec -p TasksMax -p ProtectSystem -p NoNewPrivileges -p CapabilityBoundingSet'

step "Claude's sign-in and MCP calls"
docker exec -i "$name" /opt/imap-mail-mcp/current/python/bin/python3 -I - < "$root/plesk/test/smoke.py"
in_box 'imap-mail-mcp connections --json | python3 -c "import json,sys; rows=json.load(sys.stdin); assert rows and rows[0][\"account\"]==\"zoe.adams@example.com\", rows; print(len(rows), \"connections\")"'

step "access file and license key"
in_box "$C access $(printf 'everyone_own_mailbox = true\n' | base64 | tr -d '\n')"
if in_box "$C access $(printf '[access]\nnobody = [1]\n' | base64 | tr -d '\n')"; then echo "FAIL: a broken access file was accepted"; exit 1; fi
if in_box "$C license MAILMCP1.not-a-real-license-key.0000"; then echo "FAIL: a refused key was saved"; exit 1; fi
in_box '! grep -q "^MAILMCP_LICENSE_KEY=." /etc/imap-mail-mcp/env'

step "status for the page"
in_box "$C status" | python3 -c '
import json, sys
status = json.load(sys.stdin)
for key, expected in [("master_user", True), ("service", "active"), ("healthy", True), ("mail_server", "dovecot")]:
    assert status[key] == expected, (key, status[key])
assert len(status["mailboxes"]) > 10 and len(status["connections"]) >= 1
print("status ok:", status["dovecot_version"], len(status["mailboxes"]), "mailboxes")
'

step "upgrade (install again with the service running)"
in_box "$C install && systemctl is-active imap-mail-mcp"

step uninstall
in_box "$C uninstall"
in_box '
left=0
for path in /opt/imap-mail-mcp /etc/imap-mail-mcp /var/lib/imap-mail-mcp /usr/sbin/imap-mail-mcp \
    /etc/systemd/system/imap-mail-mcp.service /etc/systemd/system/imap-mail-mcp.service.d \
    /etc/dovecot/conf.d/60-imap-mail-mcp.conf /etc/dovecot/imap-mail-mcp-master.passwd \
    /etc/nginx/imap-mail-mcp /etc/nginx/conf.d/imap-mail-mcp.conf \
    /etc/fail2ban/filter.d/imap-mail-mcp.conf /etc/fail2ban/jail.d/imap-mail-mcp.local; do
  [ -e "$path" ] && { echo "LEFT: $path"; left=1; }
done
id imap-mail-mcp >/dev/null 2>&1 && { echo "LEFT: user imap-mail-mcp"; left=1; }
getent group imap-mail-mcp >/dev/null && { echo "LEFT: group imap-mail-mcp"; left=1; }
systemctl is-active -q dovecot || { echo "FAIL: Dovecot stopped"; left=1; }
doveconf -n >/dev/null || left=1
exit $left'
printf '\nPASS: install, master user, service, sign-in, MCP calls, upgrade and uninstall\n'
