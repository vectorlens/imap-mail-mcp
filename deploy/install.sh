#!/bin/bash
# Server (root): installs the connector or updates it to one image version from GHCR. Idempotent.
#   first install:  ssh <server> 'sudo TAG=0.1.0 SITE=mcp.example.com DOMAIN=example.com ADMIN_EMAIL=admin@example.com bash -s' < deploy/install.sh
#   update:         ssh <server> 'sudo TAG=0.1.0 bash -s' < deploy/install.sh
# SITE is the connector's public host name, DOMAIN the mail domain whose mailboxes it opens, ADMIN_EMAIL (optional)
# receives reports from mail_send_feedback and approval requests for new connections. They are needed only on the
# first install, which writes them to the env file; later runs keep that file.
# The image carries the program and its default files; the server keeps only configuration and state:
#   /etc/imap-mail-mcp      env (secrets, settings) and access.toml (who sees which mailboxes)
#   /var/lib/imap-mail-mcp  connections, previews, audit log
# plus the system user imap-mail-mcp, the Podman unit /etc/containers/systemd/imap-mail-mcp.container and the admin
# command /usr/sbin/imap-mail-mcp. A version that does not answer /health is rolled back to the previous one.
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

TAG=${TAG:?give a version, e.g. TAG=0.1.0 (a release) or TAG=main (the latest commit on main)}
REPO=ghcr.io/vectorlens/imap-mail-mcp
AUTH=/etc/containers/auth-imap-mail-mcp.json
CONF=/etc/imap-mail-mcp
STATE=/var/lib/imap-mail-mcp
USERDB=/var/lib/plesk/mail/userdb
UNIT=/etc/containers/systemd/imap-mail-mcp.container
PORT=8765

say() { echo "==> $*"; }
fail() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || fail "run with sudo"
command -v podman >/dev/null && [ -x /usr/libexec/podman/quadlet ] || fail "Podman is missing: sudo dnf -y install podman"
systemctl is-active --quiet dovecot || fail "dovecot is not running"
systemctl is-active --quiet postfix || fail "postfix is not running"
if ss -ltn "sport = :$PORT" | grep -q LISTEN && ! systemctl is-active --quiet imap-mail-mcp; then
  fail "port $PORT is taken by another service"
fi
# A private copy of the image needs a registry login stored in $AUTH; the public image needs none.
auth=()
if [ -f "$AUTH" ]; then
  chmod 0600 "$AUTH"
  auth=(--authfile "$AUTH")
fi

say "image $REPO:$TAG"
podman pull --quiet ${auth[@]+"${auth[@]}"} "$REPO:$TAG" >/dev/null
image="$REPO@$(podman image inspect --format '{{.Digest}}' "$REPO:$TAG")"
from_image() { podman run --rm --network none --entrypoint cat "$image" "$1"; }

say "system user imap-mail-mcp"
id imap-mail-mcp >/dev/null 2>&1 || useradd --system --home-dir "$STATE" --no-create-home \
  --shell /usr/sbin/nologin imap-mail-mcp
uid=$(id -u imap-mail-mcp)
gid=$(id -g imap-mail-mcp)
install -d -m 0700 -o imap-mail-mcp -g imap-mail-mcp "$STATE"

say "configuration $CONF"
install -d -m 0750 -o root -g imap-mail-mcp "$CONF"
if [ ! -f "$CONF/env" ]; then
  SITE=${SITE:?give the connector's address, e.g. SITE=mcp.example.com}
  DOMAIN=${DOMAIN:?give the mailboxes' domain, e.g. DOMAIN=example.com}
  (umask 077; cat > "$CONF/env") <<ENV
MAILMCP_PUBLIC_URL=https://$SITE
MAILMCP_DOMAIN=$DOMAIN
MAILMCP_IMAP_HOST=127.0.0.1
MAILMCP_IMAP_PORT=143
MAILMCP_IMAP_SECURITY=none
MAILMCP_SMTP_HOST=127.0.0.1
MAILMCP_SMTP_PORT=465
MAILMCP_SMTP_SECURITY=ssl
MAILMCP_MASTER_USER=imap-mail-mcp
MAILMCP_MASTER_PASSWORD=$(head -c 32 /dev/urandom | base64 | tr -d '/+=' | head -c 40)
MAILMCP_SECRET_KEY=$(head -c 48 /dev/urandom | base64 | tr -d '/+=' | head -c 64)
MAILMCP_ACCESS_FILE=$CONF/access.toml
MAILMCP_MAILBOX_DB=$USERDB/userdb.db
MAILMCP_STATE_DIR=$STATE
MAILMCP_FEEDBACK_TO=${ADMIN_EMAIL:-}
MAILMCP_SEND_PER_HOUR=30
MAILMCP_SEND_PER_DAY=200
MAILMCP_PERMANENT_DELETE=0
HOST=127.0.0.1
PORT=$PORT
FORWARDED_ALLOW_IPS=127.0.0.1
ENV
  say "secrets generated in $CONF/env (not shown)"
fi
chown root:imap-mail-mcp "$CONF/env" && chmod 0640 "$CONF/env"
if [ ! -s "$CONF/access.toml" ]; then
  domain=$(sed -n 's/^MAILMCP_DOMAIN=//p' "$CONF/env")
  from_image /app/deploy/access.toml | sed "s/^domain = \"example\.com\"$/domain = \"$domain\"/" > "$CONF/access.toml.new"
  chown root:imap-mail-mcp "$CONF/access.toml.new" && chmod 0640 "$CONF/access.toml.new"
  mv "$CONF/access.toml.new" "$CONF/access.toml"
fi
# The same mounts as the service (the env file covered by /dev/null), so a problem stops here, before the unit changes.
podman run --rm --network none --user "$uid:$gid" --env-file "$CONF/env" \
  -v "$CONF:$CONF:ro" -v "/dev/null:$CONF/env:ro" -v "$USERDB:$USERDB:ro" "$image" imap-mail-mcp check \
  || fail "the access file has an error or the container does not start with these mounts"
podman run --rm --network none --user "$uid:$gid" -v "$CONF:$CONF:ro" -v "/dev/null:$CONF/env:ro" \
  --entrypoint sh "$image" -c "[ ! -s $CONF/env ]" || fail "the file $CONF/env would be visible in the container"

write_unit() {
  cat > "$UNIT" <<UNIT
# IMAP Mail MCP, the mail connector for AI assistants. Written by deploy/install.sh; Podman's Quadlet makes it a
# systemd service.
[Unit]
Description=IMAP Mail MCP (mail connector for AI assistants)
After=network-online.target dovecot.service postfix.service
Wants=network-online.target

[Container]
ContainerName=imap-mail-mcp
Image=$1
# The image is pulled by deploy/install.sh; a restart never reaches out to GHCR.
Pull=never
# Dovecot (143), Postfix (465) and nginx (8765) on loopback, as for any service on the server.
Network=host
User=$uid
Group=$gid
EnvironmentFile=$CONF/env
Volume=$CONF:$CONF:ro
# The secrets reach the service as its environment (read by Podman as root); the file itself stays out of the
# container, so code that only reads files there (an attachment parser gone wrong) does not find them.
Volume=/dev/null:$CONF/env:ro
Volume=$USERDB:$USERDB:ro
Volume=$STATE:$STATE
ReadOnly=true
NoNewPrivileges=true
DropCapability=all
# The mail server comes first: the connector gets at most one core and 1 GB.
PodmanArgs=--memory=1g --cpus=1 --pids-limit=128
LogDriver=journald

[Service]
Restart=on-failure
RestartSec=5
TimeoutStartSec=120
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl restart imap-mail-mcp
}

healthy() {
  for _ in $(seq 1 30); do
    curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}

say "service imap-mail-mcp"
previous=$(sed -n 's/^Image=//p' "$UNIT" 2>/dev/null || true)
install -d -m 0755 "$(dirname "$UNIT")"
write_unit "$image"
if ! healthy; then
  journalctl -u imap-mail-mcp -n 40 --no-pager
  if [ -n "$previous" ] && [ "$previous" != "$image" ]; then
    write_unit "$previous"
    healthy && fail "the new version does not answer; the previous one runs ($previous)"
  fi
  fail "the service does not answer"
fi

say "admin command: sudo imap-mail-mcp check|connections|revoke|audit|feedback"
cat > /usr/sbin/imap-mail-mcp <<'WRAP'
#!/bin/bash
# Admin commands of the mail connector, run inside its container with its configuration.
exec podman exec imap-mail-mcp imap-mail-mcp "$@"
WRAP
chmod 0755 /usr/sbin/imap-mail-mcp

podman image prune --force >/dev/null
say "done: $TAG ($image)"
site=$(sed -n 's|^MAILMCP_PUBLIC_URL=https://||p' "$CONF/env")
grep -q 'allow_nets=' /etc/dovecot/imap-mail-mcp-master.passwd 2>/dev/null \
  || echo "Next step: ssh <server> 'sudo TEST_MAILBOX=<mailbox@domain> bash -s' < deploy/dovecot-master.sh"
cmp -s <(from_image /app/deploy/nginx/vhost_nginx.conf) "/var/www/vhosts/system/$site/conf/vhost_nginx.conf" 2>/dev/null \
  || echo "Next step: ssh <server> 'sudo bash -s' < deploy/plesk-site.sh, then deploy/nginx.sh"
