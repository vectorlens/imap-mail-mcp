<?php
/**
 * Puts the connector in front of its site: Plesk asks this hook whenever it writes a site's web server configuration
 * (sbin/connector asks Plesk to do that for the connector's site with httpdmng --reconfigure-domain).
 *
 * Plesk asks for the *Proxy* variants when nginx proxies to Apache (the default) and for the others when nginx serves
 * the site alone; the Ssl variants (Plesk 18.0.82+) fill the HTTPS server block, the others the HTTP one, or both on
 * older Plesk. The directives redirect plain HTTP to HTTPS themselves, so they fit either block.
 */
class Modules_ImapMailMcp_WebServer extends pm_Hook_WebServer
{
    public function getDomainNginxConfig(pm_Domain $domain)
    {
        return $this->directives($domain);
    }

    public function getSslDomainNginxConfig(pm_Domain $domain)
    {
        return $this->directives($domain);
    }

    public function getDomainNginxProxyConfig(pm_Domain $domain)
    {
        return $this->directives($domain);
    }

    public function getSslDomainNginxProxyConfig(pm_Domain $domain)
    {
        return $this->directives($domain);
    }

    private function directives(pm_Domain $domain)
    {
        return Modules_ImapMailMcp_Nginx::forSite(
            $domain->getName(),
            (string) pm_Settings::get(Modules_ImapMailMcp_Nginx::SITE_SETTING, ''),
            Modules_ImapMailMcp_Nginx::filesExist()
        );
    }
}
