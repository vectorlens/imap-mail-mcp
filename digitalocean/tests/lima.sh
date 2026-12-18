#!/bin/bash
# The droplet image end to end without DigitalOcean, in a local Ubuntu 24.04 VM (Lima; the VM has the host's
# architecture, so arm64 on Apple silicon while droplets are amd64):
#   1. build: files/ copied as Packer does, scripts/05, 10, 18, 20, then 90-cleanup.sh (without zero-filling the
#      disk) and 99-img-check.sh, which must pass;
#   2. first boot: 001_onboot, then the setup as user data runs it (systemd-run, --non-interactive) with Caddy's
#      internal CA, and tests/e2e.sh;
#   3. the interactive setup run again (new time zone; the secret stays), an update and a rollback, a backup,
#      logrotate, a reboot and e2e.sh again.
# The connector image is built from this repository and loaded into the VM, as the package is not public yet.
#   digitalocean/tests/lima.sh            creates the VM imap-mail-mcp-do-test (1 CPU, 1 GiB, like the $6 droplet)
#   KEEP_VM=1 digitalocean/tests/lima.sh  leaves it running afterwards (limactl shell imap-mail-mcp-do-test)
set -euo pipefail

VM=${VM:-imap-mail-mcp-do-test}
DOMAIN=mcp.example.test
VERSION=0.0.0-test
IMAGE=ghcr.io/vectorlens/imap-mail-mcp
HERE=$(cd "$(dirname "$0")/.." && pwd)
REPO=$(dirname "$HERE")
WORK=/run/do-test

say() { printf '\n######## %s\n' "$*"; }
vm() { limactl shell --workdir / "$VM" sudo "$@"; }

say "VM $VM"
if ! limactl list --quiet | grep -qx "$VM"; then
  limactl create --tty=false --name="$VM" --vm-type=vz --cpus=1 --memory=1 --disk=12 --mount-none \
    --containerd=none template:ubuntu-24.04
fi
limactl start --tty=false "$VM" > /dev/null 2>&1 || true
vm cloud-init status --wait > /dev/null || true
vm uname -m

say "connector image $IMAGE:$VERSION (built from this repository)"
docker build --quiet -t "$IMAGE:$VERSION" --label "org.opencontainers.image.version=$VERSION" "$REPO"

say "build: files and provisioning scripts"
# Owned by root, as Packer's file provisioner (scp as root) leaves them.
COPYFILE_DISABLE=1 tar -C "$HERE" --no-xattrs -cf - files scripts tests |
  vm bash -c "rm -rf $WORK && mkdir -p $WORK && tar -xf - --no-same-owner -C $WORK"
for dir in etc opt var; do vm cp -R --preserve=mode --no-preserve=ownership "$WORK/files/$dir/." "/$dir/"; done
build_env=(env DEBIAN_FRONTEND=noninteractive "application_name=IMAP Mail MCP" "application_version=$VERSION"
  "connector_version=$VERSION" pull_connector=0)
vm "${build_env[@]}" bash "$WORK/scripts/05-packages.sh"
vm "${build_env[@]}" bash "$WORK/scripts/10-imap-mail-mcp.sh"
docker save "$IMAGE:$VERSION" | vm docker load
vm "${build_env[@]}" sh "$WORK/scripts/18-force-ssh-logout.sh"
vm "${build_env[@]}" sh "$WORK/scripts/20-application-tag.sh"

say "build: 90-cleanup.sh (dd replaced: no zero-fill of the VM disk; host keys regenerated for the next SSH login)"
vm bash -c "mkdir -p /run/fakebin && printf '#!/bin/sh\nexit 1\n' > /run/fakebin/dd && chmod +x /run/fakebin/dd &&
  PATH=/run/fakebin:\$PATH bash $WORK/scripts/90-cleanup.sh > /run/cleanup.log 2>&1; rc=\$?; ssh-keygen -A; exit \$rc"
say "build: 99-img-check.sh"
check=$(vm env TERM=dumb bash "$WORK/scripts/99-img-check.sh")
echo "$check"
grep -q '0 Tests FAILED' <<< "$check"

say "first boot: 001_onboot, then setup from user data"
vm /var/lib/cloud/scripts/per-instance/001_onboot
vm grep -q 'setup.sh --first-login' /root/.bashrc
vm systemd-run --unit imap-mail-mcp-setup --wait --collect --setenv=TLS_MODE=internal \
  "--setenv=CONNECTOR_DOMAIN=$DOMAIN" --setenv=MAIL_DOMAINS=example.com,Example.ORG --setenv=TIME_ZONE=Europe/Warsaw \
  /opt/imap-mail-mcp/setup.sh --non-interactive
vm journalctl -u imap-mail-mcp-setup --no-pager -o cat | tail -n 30
vm grep -qx 'MAILMCP_REMOTE_DOMAINS=example.com,example.org' /etc/imap-mail-mcp/env
vm bash "$WORK/tests/e2e.sh" "$DOMAIN"

say "first login after user data: prints the links and removes its hook"
vm bash -c "echo '/opt/imap-mail-mcp/setup.sh --first-login' >> /root/.bashrc && /opt/imap-mail-mcp/setup.sh --first-login" |
  grep -q 'connectorUrl=https%3A%2F%2Fmcp.example.test%2Fmcp'
vm bash -c "! grep -q 'first-login' /root/.bashrc"

say "interactive setup again: new time zone, same secret"
secret_before=$(vm sed -n 's/^MAILMCP_SECRET_KEY=//p' /etc/imap-mail-mcp/env | sha256sum)
printf '\n\nAmerica/New_York\n' | vm script -qec "TLS_MODE=internal /opt/imap-mail-mcp/setup.sh" /dev/null | tail -n 5
secret_after=$(vm sed -n 's/^MAILMCP_SECRET_KEY=//p' /etc/imap-mail-mcp/env | sha256sum)
[ "$secret_before" = "$secret_after" ] || { echo "secret key changed on re-run"; exit 1; }
vm grep -qx 'MAILMCP_TIMEZONE=America/New_York' /etc/imap-mail-mcp/env
vm docker exec imap-mail-mcp printenv MAILMCP_TIMEZONE | grep -qx America/New_York

say "update to another version, then one that does not start (rollback)"
vm docker tag "$IMAGE:$VERSION" "$IMAGE:0.0.1-test"
vm imap-mail-mcp-update 0.0.1-test
vm grep -qx 'CONNECTOR_VERSION=0.0.1-test' /etc/imap-mail-mcp/stack.env
caddy=$(vm sed -n 's/^ *image: *\(caddy:[^ ]*\).*/\1/p' /opt/imap-mail-mcp/compose.yaml)
vm docker tag "$caddy" "$IMAGE:0.0.2-broken"
if vm imap-mail-mcp-update 0.0.2-broken; then echo "a broken version was accepted"; exit 1; fi
vm grep -qx 'CONNECTOR_VERSION=0.0.1-test' /etc/imap-mail-mcp/stack.env
vm docker inspect --format '{{.Config.Image}} {{.State.Health.Status}}' imap-mail-mcp | grep -qx "$IMAGE:0.0.1-test healthy"

say "backup, watchdog, logrotate, admin command, MOTD"
vm systemctl start imap-mail-mcp-backup.service imap-mail-mcp-watchdog.service
vm journalctl -u imap-mail-mcp-backup --no-pager -o cat | tail -n 1
vm bash -c 'ls /var/backups/imap-mail-mcp/state-*.sqlite3.gz && zcat /var/backups/imap-mail-mcp/state-*.sqlite3.gz > /run/restore.sqlite3 && sqlite3 /run/restore.sqlite3 "PRAGMA integrity_check;" | grep -qx ok'
vm logrotate -f /etc/logrotate.d/imap-mail-mcp
# shellcheck disable=SC2016  # expands in the VM
vm bash -c 'ls /var/log/imap-mail-mcp/ && [ "$(stat -c %i /var/log/imap-mail-mcp/connector.log)" = "$(docker exec imap-mail-mcp stat -c %i /var/log/imap-mail-mcp/connector.log)" ]'
vm imap-mail-mcp connections
vm /etc/update-motd.d/99-imap-mail-mcp

say "reboot: the stack comes back by itself"
limactl stop "$VM" > /dev/null 2>&1
limactl start --tty=false "$VM" > /dev/null 2>&1
vm bash -c '. /opt/imap-mail-mcp/lib.sh; wait_healthy imap-mail-mcp 120 && wait_healthy imap-mail-mcp-caddy 60'
# /run is empty after a reboot.
COPYFILE_DISABLE=1 tar -C "$HERE" --no-xattrs -cf - tests | vm bash -c "mkdir -p $WORK && tar -xf - --no-same-owner -C $WORK"
vm bash "$WORK/tests/e2e.sh" "$DOMAIN"

say "all steps passed on $(vm uname -m)"
[ "${KEEP_VM:-0}" = 1 ] || limactl delete --force "$VM" > /dev/null
