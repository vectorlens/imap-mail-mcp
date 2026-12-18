#!/bin/bash
# Server (root): removes the connector and the Dovecot master user. Mail is not touched.
#   ssh <server> 'sudo bash -s' < deploy/uninstall.sh            keeps /etc/imap-mail-mcp and its state
#   ssh <server> 'sudo PURGE=1 bash -s' < deploy/uninstall.sh    also deletes them, the system user and GHCR access
# Podman stays installed: sudo dnf remove podman removes it.
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
say() { echo "==> $*"; }

site=$(sed -n 's|^MAILMCP_PUBLIC_URL=https://||p' /etc/imap-mail-mcp/env 2>/dev/null || true)

say "service"
systemctl stop imap-mail-mcp 2>/dev/null || true
rm -f /etc/containers/systemd/imap-mail-mcp.container
systemctl daemon-reload

say "Dovecot master user"
if [ -f /etc/dovecot/conf.d/60-imap-mail-mcp.conf ]; then
  tar -czf "/root/dovecot-backup-$(date +%Y%m%d-%H%M%S).tar.gz" -C /etc dovecot
  rm -f /etc/dovecot/conf.d/60-imap-mail-mcp.conf /etc/dovecot/imap-mail-mcp-master.passwd
  doveconf -n >/dev/null && systemctl reload dovecot
fi

say "program"
rm -f /usr/sbin/imap-mail-mcp
if command -v podman >/dev/null; then
  podman images --format '{{.ID}}' ghcr.io/vectorlens/imap-mail-mcp | sort -u | xargs -r podman rmi --force >/dev/null
fi
if [ "${PURGE:-0}" = 1 ]; then
  rm -rf /etc/imap-mail-mcp /var/lib/imap-mail-mcp /etc/containers/auth-imap-mail-mcp.json
  userdel imap-mail-mcp 2>/dev/null || true
fi
echo "The Plesk site stays; to remove it: plesk bin site --remove ${site:-<connector address>}"
