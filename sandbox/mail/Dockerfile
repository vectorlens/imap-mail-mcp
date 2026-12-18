# Stand-in for a Plesk mail server: AlmaLinux 9, Dovecot 2.4.5 and Postfix laid out as Plesk does it.
# Plesk's own Dovecot build (plesk-dovecot) is x86_64 only, as are Dovecot's official 2.4 packages.
FROM --platform=linux/amd64 almalinux:9

# glibc-gconv-extra is needed: without it Dovecot cannot decode ISO-8859-2 or Windows-1250 mail
# (body search and PREVIEW come out with U+FFFD).
RUN dnf -y install epel-release && rpm --import https://repo.dovecot.org/DOVECOT-REPO-GPG-2.4 \
 && printf '[dovecot-2.4]\nname=Dovecot 2.4 CE\nbaseurl=https://repo.dovecot.org/ce-2.4-latest/rhel/9/RPMS/$basearch\ngpgkey=https://repo.dovecot.org/DOVECOT-REPO-GPG-2.4\ngpgcheck=1\nenabled=1\n' > /etc/yum.repos.d/dovecot.repo \
 && dnf -y install dovecot-2.4.5 dovecot-imapd-2.4.5 dovecot-pop3d-2.4.5 dovecot-lmtpd-2.4.5 dovecot-sqlite-2.4.5 dovecot-sieve-2.4.5 dovecot-managesieved-2.4.5 dovecot-submissiond-2.4.5 \
      postfix cyrus-sasl cyrus-sasl-plain cyrus-sasl-md5 openssl python3 sqlite procps-ng \
      glibc-gconv-extra \
 && dnf clean all

# Plesk's mail owner: uid and gid 30, home /var/qmail/popuser.
RUN groupadd -g 30 popuser && useradd -u 30 -g 30 -d /var/qmail/popuser -s /usr/sbin/nologin popuser \
 && mkdir -p /var/qmail/mailnames /var/qmail/popuser /var/lib/plesk/mail/userdb /etc/dovecot/private \
 && chown popuser:popuser /var/qmail/popuser

RUN openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj '/CN=mail.example.test' \
      -keyout /etc/dovecot/private/dovecot.key -out /etc/dovecot/private/dovecot.pem \
 && cp /etc/dovecot/private/dovecot.pem /etc/postfix/postfix.pem \
 && cat /etc/dovecot/private/dovecot.key >> /etc/postfix/postfix.pem \
 && chmod 600 /etc/postfix/postfix.pem /etc/dovecot/private/dovecot.key

# Plesk's conf.d holds only its own files; the package's stock ones would override the layout.
RUN rm -f /etc/dovecot/conf.d/*.conf
COPY sandbox/mail/dovecot/dovecot.conf /etc/dovecot/dovecot.conf
COPY sandbox/mail/dovecot/10-plesk-security.conf /etc/dovecot/conf.d/10-plesk-security.conf
COPY deploy/dovecot/60-imap-mail-mcp.conf /etc/dovecot/conf.d/60-imap-mail-mcp.conf
COPY sandbox/mail/postfix/main.cf /etc/postfix/main.cf
COPY sandbox/mail/postfix/transport /etc/postfix/transport
COPY sandbox/mail/postfix/sasl-smtpd.conf /etc/sasl2/smtpd.conf
RUN postconf -M 'smtps/inet=smtps inet n - n - - smtpd' \
 && postconf -P 'smtps/inet/syslog_name=postfix/smtps' 'smtps/inet/smtpd_tls_wrappermode=yes' \
 && postconf -M 'postlog/unix-dgram=postlog unix-dgram n - n - 1 postlogd'
COPY sandbox/mail/entrypoint.sh /entrypoint.sh
COPY sandbox/mail/seed/ /seed/

EXPOSE 25 143 465 993
ENTRYPOINT ["/entrypoint.sh"]
