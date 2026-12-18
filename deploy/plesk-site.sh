#!/bin/bash
# Server (root): the connector's public address (e.g. https://mcp.example.com) as a Plesk site, with a Let's Encrypt
# certificate.
#   ssh <server> 'sudo bash -s' < deploy/plesk-site.sh
# Needs the DNS record first: an A record for the site pointing at the server (without a proxy in front).
# SITE defaults to MAILMCP_PUBLIC_URL from the env file, WEBSPACE (the Plesk subscription the site belongs to) to the
# mail domain, IP to the server's own public address. The subscription needs web hosting; if the mail domain's own
# subscription is mail only, pass another one as WEBSPACE. The site serves nothing from disk: nginx passes every request
# to the connector.
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

SITE=${SITE:-$(sed -n 's|^MAILMCP_PUBLIC_URL=https://||p' /etc/imap-mail-mcp/env 2>/dev/null)}
WEBSPACE=${WEBSPACE:-$(sed -n 's/^MAILMCP_DOMAIN=//p' /etc/imap-mail-mcp/env 2>/dev/null)}
IP=${IP:-$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1)}')}
say() { echo "==> $*"; }
fail() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || fail "run with sudo"
systemctl is-active --quiet imap-mail-mcp || fail "run deploy/install.sh first"
[ -n "$SITE" ] || fail "give the connector's address, e.g. SITE=mcp.example.com (default: MAILMCP_PUBLIC_URL in /etc/imap-mail-mcp/env)"
[ -n "$WEBSPACE" ] || fail "give the Plesk subscription for the site, e.g. WEBSPACE=example.com"
[ -n "$IP" ] || fail "cannot find the server's public address: give IP=..."

say "DNS $SITE"
resolved=$(getent ahostsv4 "$SITE" | awk 'NR==1{print $1}')
[ "$resolved" = "$IP" ] || fail "$SITE points to '${resolved:-nothing}', but must point to $IP (an A record, without a proxy)"

say "site $SITE in the subscription $WEBSPACE"
if ! plesk bin site --info "$SITE" >/dev/null 2>&1; then
  plesk bin site --create "$SITE" -webspace-name "$WEBSPACE" -hosting true -hst_type phys -www-root "$SITE" -php false
fi
# Without -hosting the site is created with no web hosting at all, and Let's Encrypt refuses it.
if [ "$(plesk db -Ne "select htype from domains where name='$SITE'")" != vrt_hst ]; then
  plesk bin site --update "$SITE" -hosting true -hst_type phys -www-root "$SITE" -php false
fi

say "Let's Encrypt certificate (Plesk renews it by itself)"
email=$(plesk bin admin --info | sed -n 's/^Email:[[:space:]]*//Ip' | head -1)
plesk bin extension --exec letsencrypt cli.php -d "$SITE" -m "$email"
plesk bin site --update "$SITE" -ssl-redirect true

if curl -fsS --max-time 10 "https://$SITE/.well-known/oauth-protected-resource/mcp" 2>/dev/null | grep -q '"resource"'; then
  say "done: https://$SITE answers with the connector"
  exit 0
fi
cat <<INFO

Last step, nginx in front of the connector (the site's directives and request limit, without the panel):
  ssh <server> 'sudo bash -s' < deploy/nginx.sh
Then: ssh <server> 'sudo TEST_MAILBOX=<mailbox@domain> bash -s' < deploy/verify.sh
INFO
