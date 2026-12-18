#!/bin/bash
# Build droplet: lays out the connector stack (files/ is already copied), pulls its images and closes the firewall.
# Nothing starts here: the stack starts on the customer's droplet once setup.sh knows its domain.
#   connector_version  tag of ghcr.io/vectorlens/imap-mail-mcp to bake in (required)
#   pull_connector     1 pulls that image into the snapshot; tests set 0 and load a locally built one
set -euo pipefail

connector_version=${connector_version:?set connector_version, e.g. 0.2.0}
pull_connector=${pull_connector:-1}
OPT=/opt/imap-mail-mcp
NOBODY=65534

echo "$connector_version" > "$OPT/VERSION"
chmod 0755 "$OPT"/*.sh /etc/update-motd.d/99-imap-mail-mcp /var/lib/cloud/scripts/per-instance/001_onboot
ln -sf "$OPT/setup.sh" /usr/local/bin/imap-mail-mcp-setup
ln -sf "$OPT/update.sh" /usr/local/bin/imap-mail-mcp-update
ln -sf "$OPT/admin.sh" /usr/local/bin/imap-mail-mcp

install -d -m 0700 /etc/imap-mail-mcp /var/backups/imap-mail-mcp
install -d -m 0700 -o "$NOBODY" -g "$NOBODY" /var/lib/imap-mail-mcp
install -d -m 0700 /var/lib/imap-mail-mcp-caddy /var/lib/imap-mail-mcp-caddy/data /var/lib/imap-mail-mcp-caddy/config
install -d -m 0755 /var/log/imap-mail-mcp

systemctl enable --now docker
caddy_image=$(sed -n 's/^ *image: *\(caddy:[^ ]*\).*/\1/p' "$OPT/compose.yaml")
docker pull --quiet "$caddy_image"
if [ "$pull_connector" = 1 ]; then
  docker pull --quiet "ghcr.io/vectorlens/imap-mail-mcp:$connector_version"
fi

# Only SSH and the web: Caddy answers ACME challenges on 80 and serves the connector on 443. Both containers use the
# host network, so Docker publishes no ports that would pass by ufw.
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable

systemctl daemon-reload
systemctl enable imap-mail-mcp-backup.timer imap-mail-mcp-watchdog.timer
systemctl enable unattended-upgrades apt-daily.timer apt-daily-upgrade.timer
