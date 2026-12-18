#!/bin/bash
# What Plesk provides before Dovecot starts: the userdb and the password files.
set -e
[ -f /etc/dovecot/plesk-users.passwd ] || : > /etc/dovecot/plesk-users.passwd
[ -f /etc/postfix/vmailbox ] || : > /etc/postfix/vmailbox
if [ ! -f /var/lib/plesk/mail/userdb/userdb.db ]; then
  sqlite3 /var/lib/plesk/mail/userdb/userdb.db 'CREATE TABLE mailbox_quota (domain_name TEXT NOT NULL,mailbox_name TEXT NOT NULL,quota TEXT NOT NULL,PRIMARY KEY (domain_name, mailbox_name)); PRAGMA journal_mode=wal;'
fi
chown -R popuser:popuser /var/lib/plesk/mail/userdb /var/qmail/mailnames
chmod 755 /var/lib/plesk/mail/userdb
chmod 644 /var/lib/plesk/mail/userdb/userdb.db*
