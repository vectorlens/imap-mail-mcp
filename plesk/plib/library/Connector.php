<?php
/**
 * The root side of the extension: sbin/connector, run by Plesk as root through pm_ApiCli::callSbin.
 */
class Modules_ImapMailMcp_Connector
{
    const SCRIPT = 'connector';

    /**
     * @return array{ok: bool, output: string, error: string}
     */
    public static function run($command, array $args = [])
    {
        try {
            $result = pm_ApiCli::callSbin(self::SCRIPT, array_merge([$command], $args), pm_ApiCli::RESULT_FULL);
        } catch (pm_Exception $e) {
            return ['ok' => false, 'output' => '', 'error' => $e->getMessage()];
        }
        $code = (int) $result['code'];
        $stdout = (string) $result['stdout'];
        $stderr = (string) $result['stderr'];
        return [
            'ok' => $code === 0,
            'output' => trim($stdout . "\n" . $stderr),
            'error' => $code === 0 ? '' : self::lastError($stderr, $stdout),
        ];
    }

    /**
     * The state of every step, as sbin/connector status reports it; null when it cannot be read.
     */
    public static function status()
    {
        $result = self::run('status');
        if (!$result['ok']) {
            return null;
        }
        $start = strpos($result['output'], '{');
        $data = json_decode($start === false ? '' : substr($result['output'], $start), true);
        return is_array($data) ? $data : null;
    }

    private static function lastError($stderr, $stdout)
    {
        foreach ([$stderr, $stdout] as $text) {
            $lines = array_values(array_filter(array_map('trim', explode("\n", $text))));
            for ($i = count($lines) - 1; $i >= 0; $i--) {
                if (strpos($lines[$i], 'ERROR: ') === 0) {
                    return substr($lines[$i], 7);
                }
            }
        }
        $all = trim($stderr . "\n" . $stdout);
        return $all === '' ? 'the command failed' : substr($all, -500);
    }
}
