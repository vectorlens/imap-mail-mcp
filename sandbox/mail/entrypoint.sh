#!/bin/bash
set -euo pipefail
# The connector's master user as deploy/dovecot-master.sh writes it; the password and the networks it may log in from
# come from the compose file (test values).
printf '%s:%s::::::allow_nets=%s\n' imap-mail-mcp "$(doveadm pw -s SHA512-CRYPT -p "${MASTER_PASSWORD:?}")" \
  "${MASTER_ALLOW_NETS:-127.0.0.1/32,::1/128}" > /etc/dovecot/imap-mail-mcp-master.passwd
chmod 600 /etc/dovecot/imap-mail-mcp-master.passwd
[ -f /etc/dovecot/plesk-users.passwd ] || : > /etc/dovecot/plesk-users.passwd
[ -f /etc/postfix/vmailbox ] || : > /etc/postfix/vmailbox
if [ ! -f /var/lib/plesk/mail/userdb/userdb.db ]; then
  sqlite3 /var/lib/plesk/mail/userdb/userdb.db 'CREATE TABLE mailbox_quota (domain_name TEXT NOT NULL,mailbox_name TEXT NOT NULL,quota TEXT NOT NULL,PRIMARY KEY (domain_name, mailbox_name));'
fi
chown -R popuser:popuser /var/lib/plesk/mail/userdb /var/qmail/mailnames
chmod 755 /var/lib/plesk/mail/userdb
chmod 644 /var/lib/plesk/mail/userdb/userdb.db
postfix start
exec dovecot -F
