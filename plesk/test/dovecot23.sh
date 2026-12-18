#!/bin/bash
# The master user in Dovecot 2.3 syntax (older Plesk servers): sbin/connector's configuration in Debian 12's
# Dovecot 2.3.19, signing in as anna@example.test from this server and refused from a public address.
#
#   plesk/test/dovecot23.sh
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# The function that writes the configuration, up to the closing brace after its case.
awk '/^dovecot_conf_text\(\)/{on=1} on{print} on&&/^  esac/{esac=1} esac&&/^}$/{exit}' "$here/../sbin/connector" > "$work/conf.sh"
cat > "$work/run.sh" <<'EOF'
set -euo pipefail
apt-get update -qq >/dev/null && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq dovecot-imapd openssl >/dev/null 2>&1
DOVECOT_PASSWD=/etc/dovecot/imap-mail-mcp-master.passwd
dovecot_version() { dovecot --version | cut -d' ' -f1; }
. /t/conf.sh
dovecot_conf_text > /etc/dovecot/conf.d/60-imap-mail-mcp.conf
echo 'anna@example.test:{PLAIN}anna-pass:5000:5000::/tmp/anna::' > /etc/dovecot/users
sed -i 's/^!include auth-system.conf.ext/#&/; s/^#!include auth-passwdfile.conf.ext/!include auth-passwdfile.conf.ext/' /etc/dovecot/conf.d/10-auth.conf
hash=$(printf secret | openssl passwd -6 -stdin)
printf 'imap-mail-mcp:{SHA512-CRYPT}%s::::::allow_nets=127.0.0.1/32,::1/128\n' "$hash" > "$DOVECOT_PASSWD"
echo "Dovecot $(dovecot --version)"
doveconf -n >/dev/null
dovecot && sleep 1
doveadm auth test -x rip=127.0.0.1 'anna@example.test*imap-mail-mcp' secret | grep -q 'auth succeeded'
echo "from this server: signed in"
if doveadm auth test -x rip=203.0.113.5 'anna@example.test*imap-mail-mcp' secret 2>&1 | grep -q 'auth succeeded'; then
  echo "FAIL: the master user worked from a public address"; exit 1
fi
echo "from a public address: refused"
EOF
docker run --rm -v "$work:/t:ro" debian:12@sha256:1d04200c2ece1d4d75a2a6f8e11ebce7d86a2ae28b34bb2c9cbb3ee9f4953e75 bash /t/run.sh
echo "PASS: Dovecot 2.3 master user"
