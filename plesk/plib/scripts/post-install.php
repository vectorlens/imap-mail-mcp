<?php
// Installs or upgrades the connector's program, configuration and systemd unit. A failure does not stop Plesk from
// installing the extension: the page shows it with a "Try again" button.
pm_Context::init('imap-mail-mcp');

$result = Modules_ImapMailMcp_Connector::run('install');
pm_Settings::set('install_error', $result['ok'] ? '' : $result['error']);
echo $result['output'];
if (!$result['ok']) {
    fwrite(STDERR, "IMAP Mail MCP: " . $result['error'] . "\n");
}
exit(0);
