<?php
/**
 * The settings page's model, without Plesk calls: steps and their state from the server's status, the links into
 * Claude, the first questions and the access file. Tested with plain PHP (plesk/test/page_test.php).
 */
class Modules_ImapMailMcp_Page
{
    const CONNECTOR_NAME = 'Company mail';

    const QUESTIONS = [
        'What came into my mailbox today that still needs an answer?',
        'Find the latest invoice I received and tell me the amount and the due date.',
        'Which messages from this week am I still waiting for a reply to?',
    ];

    /**
     * Why setup cannot go on on this server, in the administrator's words; null when it can.
     */
    public static function blocker($status)
    {
        if ($status === null) {
            return 'The connector\'s status cannot be read. Use "Try again" to reinstall the program.';
        }
        if (($status['arch'] ?? '') !== 'x86_64') {
            return 'IMAP Mail MCP runs on x86_64 servers for now; this server is ' . ($status['arch'] ?? 'unknown') . '.';
        }
        if (($status['mail_server'] ?? '') === 'courier') {
            return 'This server\'s mail runs on Courier-IMAP. The connector needs Dovecot: in Plesk, go to Tools & Settings '
                . '→ Updates → Add/Remove Components → Mail hosting features, and choose Dovecot.';
        }
        if (($status['mail_server'] ?? '') !== 'dovecot') {
            return 'No IMAP server was found. Install Plesk\'s mail server with Dovecot (Tools & Settings → Updates → '
                . 'Add/Remove Components).';
        }
        if (empty($status['installed'])) {
            return 'The connector\'s program is not installed yet. Use "Try again".';
        }
        return null;
    }

    public static function addressReady($status)
    {
        return $status !== null && !empty($status['public_url']) && !empty($status['healthy'])
            && !empty($status['certificate']) && !empty($status['master_user']);
    }

    public static function mcpUrl($status)
    {
        return empty($status['public_url']) ? '' : rtrim($status['public_url'], '/') . '/mcp';
    }

    /**
     * The four steps: number, key, title, state (done, current, later) and a one-line summary of what is set up.
     */
    public static function steps($status, array $shares)
    {
        $address = self::addressReady($status);
        $connected = $status !== null && !empty($status['connections']);
        $steps = [
            [
                'key' => 'address',
                'title' => 'Connector address',
                'done' => $address,
                'summary' => $address ? preg_replace('#^https://#', '', $status['public_url']) : '',
            ],
            [
                'key' => 'mailboxes',
                'title' => 'Who sees which mailboxes',
                'done' => $address,
                'summary' => self::accessSummary($shares, !empty($status['license_key'])),
            ],
            [
                'key' => 'claude',
                'title' => 'Add to Claude',
                'done' => $address && $connected,
                'summary' => $connected ? self::connectionsSummary($status['connections']) : '',
            ],
            [
                'key' => 'question',
                'title' => 'Ask the first question',
                'done' => false,
                'summary' => '',
            ],
        ];
        $current = null;
        foreach ($steps as $i => $step) {
            if ($current === null && !$step['done']) {
                $current = $i;
            }
        }
        foreach ($steps as $i => &$step) {
            $step['number'] = $i + 1;
            $step['state'] = $step['done'] ? 'done' : ($i === $current ? 'current' : 'later');
        }
        return $steps;
    }

    public static function accessSummary(array $shares, $licensed)
    {
        if (!$shares || !$licensed) {
            return 'Each person their own mailbox';
        }
        $count = count($shares);
        return 'Each person their own mailbox, ' . $count . ($count === 1 ? ' person with' : ' people with') . ' shared mailboxes';
    }

    private static function connectionsSummary(array $connections)
    {
        $accounts = array_unique(array_map(function ($row) {
            return $row['account'];
        }, $connections));
        $count = count($accounts);
        return $count === 1 ? '1 person connected' : $count . ' people connected';
    }

    public static function claudeUrl($mcpUrl, $owner = false)
    {
        $base = $owner ? 'https://claude.ai/admin-settings/connectors' : 'https://claude.ai/customize/connectors';
        return $base . '?' . http_build_query([
            'modal' => 'add-custom-connector',
            'connectorName' => self::CONNECTOR_NAME,
            'connectorUrl' => $mcpUrl,
        ], '', '&', PHP_QUERY_RFC3986);
    }

    public static function questionUrl($question)
    {
        return 'https://claude.ai/new?q=' . rawurlencode($question);
    }

    public static function defaultSite(array $webspaces)
    {
        return $webspaces ? 'mcp.' . $webspaces[0] : '';
    }

    /**
     * Shared mailboxes from the form: one row per person, "anna@example.com" => "office@example.com, sales@...".
     * Returns [shares, errors]; shares maps a person to the other mailboxes they open.
     */
    public static function parseShares(array $people, array $mailboxes, array $existing)
    {
        $shares = [];
        $errors = [];
        $known = array_flip(array_map('strtolower', $existing));
        foreach ($people as $i => $person) {
            $person = strtolower(trim((string) $person));
            $list = strtolower(trim((string) ($mailboxes[$i] ?? '')));
            if ($person === '' && $list === '') {
                continue;
            }
            if (!self::isAddress($person)) {
                $errors[] = "\"$person\" is not a mailbox address";
                continue;
            }
            $others = [];
            foreach (preg_split('/[\s,;]+/', $list, -1, PREG_SPLIT_NO_EMPTY) as $mailbox) {
                if (!self::isAddress($mailbox)) {
                    $errors[] = "\"$mailbox\" is not a mailbox address";
                } elseif ($known && !isset($known[$mailbox])) {
                    $errors[] = "there is no mailbox $mailbox on this server";
                } elseif ($mailbox !== $person) {
                    $others[$mailbox] = true;
                }
            }
            if ($known && !isset($known[$person])) {
                $errors[] = "there is no mailbox $person on this server";
                continue;
            }
            if ($others) {
                $shares[$person] = array_merge($shares[$person] ?? [], array_keys($others));
            }
        }
        return [$shares, $errors];
    }

    public static function isAddress($value)
    {
        return (bool) preg_match('/^[a-z0-9][a-z0-9._%+\'&-]*@([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/', $value);
    }

    /**
     * The access file: every mailbox opens its own; with the team edition, the people listed also open the shared
     * mailboxes named for them.
     */
    public static function accessToml(array $shares)
    {
        $lines = [
            '# Who sees which mailboxes in IMAP Mail MCP. Written by the Plesk extension\'s page; edit it there.',
            '# Every mailbox on the server signs in with its own password and opens its own mailbox.',
            'everyone_own_mailbox = true',
        ];
        if ($shares) {
            $lines[] = '';
            $lines[] = '# Shared mailboxes (team edition): these people also open the mailboxes listed for them.';
            $lines[] = '[access]';
            ksort($shares);
            foreach ($shares as $person => $others) {
                $all = array_merge([$person], $others);
                $lines[] = self::quote($person) . ' = [' . implode(', ', array_map([self::class, 'quote'], $all)) . ']';
            }
        }
        return implode("\n", $lines) . "\n";
    }

    private static function quote($value)
    {
        return '"' . addcslashes($value, "\"\\") . '"';
    }
}
