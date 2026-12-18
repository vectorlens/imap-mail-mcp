#!/bin/bash
# The extension in Plesk itself (Plesk's official image plesk/plesk): install from the ZIP with
# `plesk bin extension -i`, a subscription with a mailbox, the settings page through Plesk's panel (sign-in link,
# forgery protection token, flash messages), the connector's site as a subdomain, the nginx directives through the
# web server hook and what they let through, and `plesk bin extension -u` leaving nothing behind.
#
#   plesk/build/package.sh && plesk/test/plesk.sh [dist/plesk/imap-mail-mcp-<version>-<release>.zip]
#
# The image boots with systemd. On a Mac (x86 emulation) systemd cannot start Plesk's units, so the container runs
# without systemd and the test starts the database and the panel by hand. Without systemd the connector's service
# cannot start: installing the program stops with a clear message, which the page shows. The service, the master
# user, the sign-in and MCP calls are tested on a server with systemd in plesk/test/systemd.sh.
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
zip_file=${1:-$(ls -t "$root"/dist/plesk/imap-mail-mcp-*.zip | head -1)}
image=${PLESK_IMAGE:-plesk/plesk:latest}
name=imap-mail-mcp-plesk-panel
C=/opt/psa/admin/sbin/modules/imap-mail-mcp/connector
PAGE=https://127.0.0.1:8443/modules/imap-mail-mcp/index.php/index

step() { printf '\n--- %s\n' "$*"; }
in_box() { docker exec "$name" bash -c "$1" 2>&1 | { grep -v 'Cannot connect to the task manager' || true; }; }
fail() { echo "FAIL: $*"; exit 1; }

docker rm -f "$name" >/dev/null 2>&1 || true
# cgroupns=host: Plesk's license check looks for Docker in /proc/1/cgroup.
docker run -d --name "$name" --platform linux/amd64 --cgroupns=host --entrypoint sleep "$image" infinity >/dev/null
[ -n "${KEEP:-}" ] || trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT

step "database and panel"
in_box 'install -d -m 755 -o mysql -g root /run/mysqld /run/lock/lmlib
  (mariadbd --user=mysql >/tmp/mariadb.log 2>&1 &)
  for _ in $(seq 1 60); do mysqladmin ping -s >/dev/null 2>&1 && break; sleep 1; done
  (/usr/sbin/sw-engine-fpm --fpm-config /etc/sw-engine/sw-engine-fpm.conf -c /usr/local/psa/admin/conf/php.ini --nodaemonize --pid /run/sw-engine.pid >/tmp/sw-engine.log 2>&1 &)
  (/usr/sbin/sw-cp-serverd -c /etc/sw-cp-server/config >/tmp/sw-cp-server.log 2>&1 &)
  for _ in $(seq 1 60); do curl -sk -o /dev/null https://127.0.0.1:8443/login_up.php && break; sleep 1; done
  plesk version | head -2'

step "the container's address for hosting, a subscription and a mailbox"
in_box 'ip=$(hostname -I | cut -d" " -f1)
  plesk bin ipmanage --reread >/dev/null 2>&1 || true
  for old in $(plesk bin ipmanage -l | awk "NR>1 {print \$3}" | cut -d: -f2 | cut -d/ -f1); do
    [ "$old" = "$ip" ] || plesk bin ipmanage -r "$old" >/dev/null 2>&1 || true
  done
  plesk bin ipmanage -u "$ip" -type shared >/dev/null
  password="$(openssl rand -hex 12)Aa1!"
  # Without systemd Plesk cannot register the PHP-FPM service; the subscription exists all the same.
  plesk bin subscription --create example.test -owner admin -service-plan "Default Domain" -ip "$ip" -login exampletest -passwd "$password" >/dev/null 2>&1 || true
  plesk bin subscription --info example.test >/dev/null
  plesk bin mail --create anna@example.test -passwd "$password" -mailbox true >/dev/null
  echo "mailboxes: $(sqlite3 /var/lib/plesk/mail/userdb/userdb.db "select mailbox_name || \"@\" || domain_name from mailbox_quota")"'

step "install the ZIP"
docker cp "$zip_file" "$name:/root/imap-mail-mcp.zip"
in_box 'plesk bin extension -i /root/imap-mail-mcp.zip | tail -1 && plesk bin extension -l | grep imap-mail-mcp'

step "the settings page in the panel"
in_box "url=\$(plesk login | grep -m1 -v localhost | sed 's#https://[^/]*#https://127.0.0.1:8443#')
  curl -sk -c /tmp/jar -b /tmp/jar -L -o /dev/null \"\$url\"
  curl -sk -c /tmp/jar -b /tmp/jar -o /tmp/page.html $PAGE/index"
page_text() {
  docker exec "$name" python3 -c '
import html, re, sys
s = open(sys.argv[1]).read()
body = s[s.find("id=\"imm\""):]
body = re.sub(r"<script.*?</script>", "", body, flags=re.S)
print(re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body)))[:4000])
' "$1"
}
text=$(page_text /tmp/page.html)
echo "$text" | cut -c1-600
for expected in "Connector address" "Who sees which mailboxes" "Add to Claude" "Ask the first question" \
    "does not run systemd" "Try again"; do
  [[ $text == *"$expected"* ]] || fail "the page lacks \"$expected\""
done
in_box 'grep -q "name=\"site\" value=\"mcp.example.test\"" /tmp/page.html' || fail "the address is not prefilled"

step "the setup button (POST with Plesk's forgery protection token)"
in_box "token=\$(grep -o 'id=\"forgery_protection_token\" content=\"[^\"]*' /tmp/page.html | sed 's/.*content=\"//')
  [ -n \"\$token\" ]
  curl -sk -c /tmp/jar -b /tmp/jar -o /dev/null -w '%{http_code} %{redirect_url}\n' -X POST \
    --data-urlencode site=mcp.example.test --data-urlencode webspace=example.test \
    --data-urlencode forgery_protection_token=\"\$token\" $PAGE/setup
  curl -sk -c /tmp/jar -b /tmp/jar -o /tmp/after.html $PAGE/index
  echo \"without the token: \$(curl -sk -c /tmp/jar -b /tmp/jar -o /dev/null -w '%{http_code}' -X POST \
    --data-urlencode site=other.example.test --data-urlencode webspace=example.test $PAGE/setup)\""
in_box 'plesk db -Ne "select value from ModuleSettings s join Modules m on m.id = s.module_id where m.name = \"imap-mail-mcp\" and s.name = \"site\""' \
  | grep -qx mcp.example.test || fail "a POST without the forgery protection token changed the settings"
in_box 'grep -o "Setup stopped: [^\"]*" /tmp/after.html | head -1' | grep -q "does not run systemd" \
  || fail "the page did not show why setup stopped"
echo "setup stopped with the message on the page, as expected without systemd"

step "the connector's site and its nginx directives (setup's steps, without the service)"
in_box "install -d -m 0750 /etc/imap-mail-mcp && $C site mcp.example.test example.test && $C nginx mcp.example.test"
in_box 'nginx -t 2>&1 | tail -1; nginx'
in_box 'conf=/var/www/vhosts/system/mcp.example.test/conf/nginx.conf
  [ "$(grep -c "IMAP Mail MCP" "$conf")" = 1 ] && ! grep -q "IMAP Mail MCP" /var/www/vhosts/system/example.test/conf/nginx.conf'
in_box 'ip=$(hostname -I | cut -d" " -f1); sleep 1
  check() { code=$(curl -sk -o /dev/null -w "%{http_code}" --resolve "mcp.example.test:443:$ip" "https://mcp.example.test$1"); echo "$1 $code"; [ "$code" = "$2" ]; }
  check /mcp 403 && check /token 403 && check /register 403 && check /health 404 && check /index.html 404 \
    && check /plesk-stat/ 404 && check /authorize 502 && check /.well-known/oauth-authorization-server 502
  code=$(curl -s -o /dev/null -w "%{http_code}" --resolve "mcp.example.test:80:$ip" http://mcp.example.test/mcp); echo "http /mcp $code"; [ "$code" = 301 ]
  echo "allow $ip;" >> /etc/nginx/imap-mail-mcp/ai-clients.conf && nginx -s reload && sleep 1
  check /mcp 502
  sed -i "/allow $ip;/d" /etc/nginx/imap-mail-mcp/ai-clients.conf && nginx -s reload'
echo "(403: not an AI client's address; 502: allowed, and the connector is not running in this container)"

step "uninstall"
in_box 'plesk bin extension -u imap-mail-mcp | tail -1'
in_box 'left=0
  for path in /opt/psa/admin/plib/modules/imap-mail-mcp /opt/psa/admin/sbin/modules/imap-mail-mcp \
      /opt/psa/admin/htdocs/modules/imap-mail-mcp /opt/psa/admin/share/modules/imap-mail-mcp \
      /etc/nginx/imap-mail-mcp /etc/nginx/conf.d/imap-mail-mcp.conf /etc/imap-mail-mcp /opt/imap-mail-mcp \
      /var/lib/imap-mail-mcp /usr/sbin/imap-mail-mcp /etc/systemd/system/imap-mail-mcp.service; do
    [ -e "$path" ] && { echo "LEFT: $path"; left=1; }
  done
  plesk bin site --info mcp.example.test >/dev/null 2>&1 && { echo "LEFT: site mcp.example.test"; left=1; }
  plesk bin site --info example.test >/dev/null 2>&1 || { echo "FAIL: the subscription example.test is gone"; left=1; }
  [ "$(plesk db -Ne "select count(*) from ModuleSettings s join Modules m on m.id = s.module_id where m.name = \"imap-mail-mcp\"")" = 0 ] || { echo "LEFT: settings"; left=1; }
  nginx -t >/dev/null 2>&1 || { echo "FAIL: nginx configuration broken"; nginx -t; left=1; }
  exit $left'
printf '\nPASS: install from the ZIP, the page, setup message, site, nginx directives and uninstall in Plesk\n'
