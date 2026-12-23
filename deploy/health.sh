#!/bin/bash
# Server (root), read-only: the state of mail, web and the connector, to compare before and after every change.
#   ssh <server> 'sudo bash -s' < deploy/health.sh
# Append it to a change script to see the state right after the change:
#   cat deploy/install.sh deploy/health.sh | ssh <server> 'sudo TAG=1.0.0 bash -s'
# Reads no mail; IMAP sessions are only counted.
set +e +u
echo; echo "===== SERVER STATE $(date '+%H:%M:%S')"
for s in dovecot postfix nginx httpd sw-cp-server sw-engine fail2ban imap-mail-mcp; do
  printf '%-18s %s\n' "$s" "$(systemctl is-active "$s" 2>/dev/null)"
done
banner() { timeout 8 bash -c "exec 3<>/dev/tcp/127.0.0.1/$1; head -1 <&3" 2>/dev/null | tr -d '\r' | cut -c1-40; }
tlsbanner() { timeout 6 openssl s_client -connect "127.0.0.1:$1" -quiet </dev/null 2>/dev/null | tr -d '\r' | head -1 | cut -c1-40; }
printf '%-18s %s\n' "imap 143" "$(banner 143)"
printf '%-18s %s\n' "imaps 993" "$(tlsbanner 993)"
printf '%-18s %s\n' "smtp 25" "$(banner 25)"
printf '%-18s %s\n' "smtps 465" "$(tlsbanner 465)"
printf '%-18s %s\n' "submission 587" "$(banner 587) [listening: $(ss -ltnH 'sport = :587' | awk '{print $4}' | tr '\n' ' ')]"
printf '%-18s %s\n' "doveconf" "$(doveconf -n >/dev/null 2>&1 && echo ok || echo ERROR)"
printf '%-18s %s\n' "nginx -t" "$(nginx -t >/dev/null 2>&1 && echo ok || echo ERROR)"
printf '%-18s %s\n' "IMAP connections" "$(doveadm who -1 2>/dev/null | tail -n +2 | wc -l)"
site=$(sed -n 's|^MAILMCP_PUBLIC_URL=https://||p' /etc/imap-mail-mcp/env 2>/dev/null)
for u in ${site:+https://$site/} https://127.0.0.1:8443/; do
  printf '%-18s %s\n' "${u#https://}" "HTTP $(curl -sk -o /dev/null -m 10 -w '%{http_code}' "$u")"
done
printf '%-18s %s\n' "mcp locally" "$(curl -s -m 5 http://127.0.0.1:8765/health 2>/dev/null || echo none)"
printf '%-18s %s\n' "load" "$(cut -d' ' -f1-3 /proc/loadavg), free $(free -m | awk '/^Mem:/{print $7}') MB"
