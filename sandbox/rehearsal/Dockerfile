# A stand-in for a Plesk mail server before deployment, to rehearse deploy/*.sh: the sandbox mail image
# (Dovecot 2.4.5 and Postfix as in Plesk) run by systemd, without the master user, with a sudo account "admin".
FROM imap-mail-mcp-sandbox-mail
RUN dnf -y install systemd sudo iproute procps-ng && dnf clean all \
 && rm -f /etc/dovecot/conf.d/60-imap-mail-mcp.conf && postconf -e maillog_file=/var/log/maillog \
 && useradd -m admin && echo 'admin ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/admin
COPY prepare.sh /usr/local/sbin/prepare.sh
COPY prepare.service /etc/systemd/system/prepare.service
RUN chmod +x /usr/local/sbin/prepare.sh && systemctl enable prepare.service dovecot.service postfix.service \
 && systemctl mask systemd-logind.service getty.target console-getty.service
STOPSIGNAL SIGRTMIN+3
ENTRYPOINT ["/usr/sbin/init"]
