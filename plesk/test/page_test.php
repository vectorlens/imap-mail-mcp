<?php
// The settings page's model without Plesk:  php plesk/test/page_test.php
require __DIR__ . '/../plib/library/Page.php';
require __DIR__ . '/../plib/library/Nginx.php';

$failures = 0;
function check($label, $condition)
{
    global $failures;
    echo ($condition ? 'ok    ' : 'FAIL  ') . $label . "\n";
    if (!$condition) {
        $failures++;
    }
}

$status = [
    'arch' => 'x86_64', 'mail_server' => 'dovecot', 'installed' => true, 'public_url' => '', 'healthy' => false,
    'certificate' => false, 'master_user' => false, 'connections' => [], 'pending' => [], 'license_key' => false,
    'mailboxes' => ['anna@example.com', 'office@example.com', 'sales@example.net'],
];
$P = 'Modules_ImapMailMcp_Page';

$states = function ($status) use ($P) {
    return array_map(function ($step) {
        return $step['state'];
    }, $P::steps($status, []));
};

check('a fresh server starts at the address', $states($status) === ['current', 'later', 'later', 'later']);
check('nothing blocks a Dovecot server', $P::blocker($status) === null);
check('Courier is named', strpos($P::blocker(['mail_server' => 'courier'] + $status), 'Courier-IMAP') !== false);
check('arm servers are refused', strpos($P::blocker(['arch' => 'aarch64'] + $status), 'x86_64') !== false);
check('an unreadable status asks to try again', strpos($P::blocker(null), 'Try again') !== false);

$running = ['public_url' => 'https://mcp.example.com', 'healthy' => true, 'certificate' => true, 'master_user' => true] + $status;
check('with the address done, Claude is next', $states($running) === ['done', 'done', 'current', 'later']);
check('no certificate keeps the address open', $states(['certificate' => false] + $running)[0] === 'current');
$connected = ['connections' => [['account' => 'anna@example.com'], ['account' => 'anna@example.com']]] + $running;
check('a connection moves to the first question', $states($connected) === ['done', 'done', 'done', 'current']);
check('the summary counts people, not connections', $P::steps($connected, [])[2]['summary'] === '1 person connected');
check('the address summary is the host', $P::steps($running, [])[0]['summary'] === 'mcp.example.com');

check(
    'Claude link with name and url',
    $P::claudeUrl('https://mcp.example.com/mcp') ===
    'https://claude.ai/customize/connectors?modal=add-custom-connector&connectorName=Company%20mail&connectorUrl=https%3A%2F%2Fmcp.example.com%2Fmcp'
);
check('owner link', strpos($P::claudeUrl('https://mcp.example.com/mcp', true), 'https://claude.ai/admin-settings/connectors?') === 0);
check('question link', $P::questionUrl('Hi there?') === 'https://claude.ai/new?q=Hi%20there%3F');
check('default site', $P::defaultSite(['example.com', 'example.net']) === 'mcp.example.com');

list($shares, $errors) = $P::parseShares(
    ['Anna@example.com', '', 'nobody@example.com'],
    ['office@example.com, sales@example.net anna@example.com', '', 'office@example.com'],
    $status['mailboxes']
);
check('shares keep other mailboxes only', $shares === ['anna@example.com' => ['office@example.com', 'sales@example.net']]);
check('unknown mailboxes are errors', $errors === ['there is no mailbox nobody@example.com on this server']);
list(, $errors) = $P::parseShares(['anna@example.com'], ['office'], []);
check('a bare name is not an address', $errors === ['"office" is not a mailbox address']);

check('everyone own by default', $P::accessToml([]) === "# Who sees which mailboxes in IMAP Mail MCP. Written by the Plesk extension's page; edit it there.\n"
    . "# Every mailbox on the server signs in with its own password and opens its own mailbox.\neveryone_own_mailbox = true\n");
check(
    'shared mailboxes in [access]',
    strpos($P::accessToml(['anna@example.com' => ['office@example.com']]),
        "[access]\n\"anna@example.com\" = [\"anna@example.com\", \"office@example.com\"]\n") !== false
);
check('summary without a license', $P::accessSummary(['a@example.com' => ['b@example.com']], false) === 'Each person their own mailbox');
check('summary with shares', $P::accessSummary(['a@example.com' => ['b@example.com']], true) === 'Each person their own mailbox, 1 person with shared mailboxes');

$N = 'Modules_ImapMailMcp_Nginx';
check('nginx: nothing for other sites', $N::forSite('example.com', 'mcp.example.com', true) === '');
check('nginx: nothing before the files exist', $N::forSite('mcp.example.com', 'mcp.example.com', false) === '');
check('nginx: nothing before setup', $N::forSite('mcp.example.com', '', true) === '');
$directives = $N::forSite('MCP.example.com', 'mcp.example.com', true);
check('nginx: the API only for the AI clients', strpos($directives, "include /etc/nginx/imap-mail-mcp/ai-clients.conf;\n        deny all;") !== false);
check('nginx: the rest is 404', strpos($directives, "return 404;") !== false);
check('nginx: variables stay for nginx', strpos($directives, 'proxy_set_header Host $host;') !== false);

echo $failures ? "$failures failed\n" : "all passed\n";
exit($failures ? 1 : 0);
