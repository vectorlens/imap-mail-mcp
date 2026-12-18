<?php
// Removes everything the extension added: the service, the program, its configuration and state, the Dovecot master
// user, the nginx files, the fail2ban jail and the site the extension created. Mail is not touched.
pm_Context::init('imap-mail-mcp');

$result = Modules_ImapMailMcp_Connector::run('uninstall');
echo $result['output'];
if (!$result['ok']) {
    fwrite(STDERR, "IMAP Mail MCP: " . $result['error'] . "\n");
}
exit(0);
