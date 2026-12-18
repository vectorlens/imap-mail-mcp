<?php
/**
 * The extension's one page: numbered steps with one primary button, and the actions behind its forms.
 * Plesk checks the forgery protection token of every POST to the panel before an action runs.
 */
class IndexController extends pm_Controller_Action
{
    protected $_accessLevel = 'admin';

    public function indexAction()
    {
        $status = Modules_ImapMailMcp_Connector::status();
        $shares = $this->shares();
        $webspaces = $this->webspaces();
        $this->view->pageTitle = 'IMAP Mail MCP';
        $this->view->status = $status;
        $this->view->blocker = Modules_ImapMailMcp_Page::blocker($status);
        $this->view->installError = (string) pm_Settings::get('install_error', '');
        $this->view->steps = Modules_ImapMailMcp_Page::steps($status, $shares);
        $this->view->mcpUrl = Modules_ImapMailMcp_Page::mcpUrl($status);
        $this->view->webspaces = $webspaces;
        $site = $status && !empty($status['public_url']) ? preg_replace('#^https://#', '', $status['public_url']) : '';
        $this->view->site = $site ?: (string) pm_Settings::get('site', Modules_ImapMailMcp_Page::defaultSite($webspaces));
        $this->view->webspace = (string) pm_Settings::get('webspace', $webspaces ? $webspaces[0] : '');
        $this->view->shares = $shares;
        $urls = [];
        foreach (['setup', 'access', 'approve', 'repair'] as $action) {
            $urls[$action] = pm_Context::getActionUrl('index', $action);
        }
        $this->view->urls = $urls;
        $this->view->baseUrl = pm_Context::getBaseUrl();
    }

    public function setupAction()
    {
        if (!$this->getRequest()->isPost()) {
            return $this->back();
        }
        $site = strtolower(trim((string) $this->getRequest()->getParam('site')));
        $webspace = (string) $this->getRequest()->getParam('webspace');
        if (!in_array($webspace, $this->webspaces(), true)) {
            $this->_status->addError('Choose a subscription with web hosting for the address.');
            return $this->back('address');
        }
        pm_Settings::set('site', $site);
        pm_Settings::set('webspace', $webspace);
        // The web server hook (hooks/WebServer.php) adds the connector's nginx directives to this site only.
        pm_Settings::set(Modules_ImapMailMcp_Nginx::SITE_SETTING, $site);
        $result = Modules_ImapMailMcp_Connector::run('setup', [$site, $webspace]);
        if (!$result['ok']) {
            $this->_status->addError('Setup stopped: ' . $result['error']);
            return $this->back('address');
        }
        foreach (explode("\n", $result['output']) as $line) {
            if (strpos($line, 'WARNING: ') === 0) {
                $this->_status->addWarning(substr($line, 9));
            }
        }
        $this->_status->addInfo('The connector runs at https://' . $site . '/mcp.');
        return $this->back('claude');
    }

    public function accessAction()
    {
        if (!$this->getRequest()->isPost()) {
            return $this->back();
        }
        $request = $this->getRequest();
        $key = trim((string) $request->getParam('license_key'));
        if ($key !== '' || $request->getParam('remove_license')) {
            $result = Modules_ImapMailMcp_Connector::run('license', [$request->getParam('remove_license') ? '-' : $key]);
            if (!$result['ok']) {
                $this->_status->addError('License key: ' . $result['error']);
                return $this->back('mailboxes');
            }
            $this->_status->addInfo(trim(preg_replace('/^==> /m', '', $result['output'])));
        }
        $status = Modules_ImapMailMcp_Connector::status();
        list($shares, $errors) = Modules_ImapMailMcp_Page::parseShares(
            (array) $request->getParam('person', []),
            (array) $request->getParam('shared', []),
            $status ? (array) $status['mailboxes'] : []
        );
        if ($errors) {
            $this->_status->addError('Not saved: ' . implode('; ', $errors) . '.');
            return $this->back('mailboxes');
        }
        $licensed = $status && !empty($status['license_key']);
        $toml = Modules_ImapMailMcp_Page::accessToml($licensed ? $shares : []);
        $result = Modules_ImapMailMcp_Connector::run('access', [base64_encode($toml)]);
        if (!$result['ok']) {
            $this->_status->addError('Not saved: ' . $result['error']);
            return $this->back('mailboxes');
        }
        pm_Settings::set('shares', json_encode($shares));
        $this->_status->addInfo('Saved: ' . Modules_ImapMailMcp_Page::accessSummary($shares, $licensed) . '.');
        return $this->back('mailboxes');
    }

    public function approveAction()
    {
        if (!$this->getRequest()->isPost()) {
            return $this->back();
        }
        $account = strtolower(trim((string) $this->getRequest()->getParam('account')));
        if (!Modules_ImapMailMcp_Page::isAddress($account)) {
            return $this->back();
        }
        $result = Modules_ImapMailMcp_Connector::run('approve', [$account]);
        if ($result['ok']) {
            $this->_status->addInfo($result['output']);
        } else {
            $this->_status->addError($result['error']);
        }
        return $this->back('approvals');
    }

    public function repairAction()
    {
        if (!$this->getRequest()->isPost()) {
            return $this->back();
        }
        $result = Modules_ImapMailMcp_Connector::run('install');
        pm_Settings::set('install_error', $result['ok'] ? '' : $result['error']);
        if ($result['ok']) {
            $this->_status->addInfo('The program is installed.');
        } else {
            $this->_status->addError($result['error']);
        }
        return $this->back();
    }

    private function back($step = null)
    {
        $url = pm_Context::getActionUrl('index', 'index') . ($step ? '#step-' . $step : '');
        $this->_redirect($url, ['prependBase' => false]);
    }

    private function shares()
    {
        $shares = json_decode((string) pm_Settings::get('shares', '{}'), true);
        return is_array($shares) ? $shares : [];
    }

    /**
     * Subscriptions with web hosting, where the connector's address can be created as a site.
     */
    private function webspaces()
    {
        $names = [];
        foreach (pm_Domain::getAllDomains(true) as $domain) {
            if ($domain->hasHosting()) {
                $names[] = $domain->getName();
            }
        }
        sort($names);
        return $names;
    }
}
