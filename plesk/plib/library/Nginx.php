<?php
/**
 * The connector's nginx directives for its site's HTTPS server block, added by the web server hook.
 *
 * What the internet reaches:
 *   the AI clients' servers only (Claude's and ChatGPT's outbound addresses): /mcp, /token, /register, /revoke
 *   browsers, at most 30 requests a minute per address: /, /authorize, /sign-in, /sign-in/cancel, /approve, the font
 *     and the OAuth discovery documents; /upload/<token> (files to attach, team edition) with bodies up to 26 MB
 *   everything else, Plesk's web statistics and /health included: 404
 *   plain HTTP: a redirect to HTTPS
 * Let's Encrypt's /.well-known/acme-challenge/ stays with Plesk's own locations.
 */
class Modules_ImapMailMcp_Nginx
{
    const SITE_SETTING = 'connector_site';
    // Written by sbin/connector; without them the directives would break nginx for every site, so none are given.
    const ALLOW_FILE = '/etc/nginx/imap-mail-mcp/ai-clients.conf';
    const ZONE_FILE = '/etc/nginx/conf.d/imap-mail-mcp.conf';

    /**
     * The directives for $site's HTTPS server block, or '' for every other site and before setup.
     */
    public static function forSite($site, $connectorSite, $filesExist)
    {
        if ($connectorSite === '' || strcasecmp($site, $connectorSite) !== 0 || !$filesExist) {
            return '';
        }
        return self::directives();
    }

    public static function filesExist()
    {
        return is_file(self::ALLOW_FILE) && is_file(self::ZONE_FILE);
    }

    public static function directives()
    {
        $allow = self::ALLOW_FILE;
        $proxy = <<<'PROXY'
        proxy_pass http://127.0.0.1:8765;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header Connection "";
PROXY;
        return <<<NGINX
    # IMAP Mail MCP (Plesk extension imap-mail-mcp)
    add_header Strict-Transport-Security "max-age=31536000" always;

    location ~ ^/(mcp|token|register|revoke)$ {
        if (\$scheme != https) { return 301 https://\$host\$request_uri; }
        include $allow;
        deny all;
$proxy
        proxy_buffering off;
        proxy_read_timeout 300s;
        client_max_body_size 2m;
    }

    location ~ ^/(|authorize|sign-in|sign-in/cancel|approve|manrope\.ttf|\.well-known/oauth-authorization-server|\.well-known/oauth-protected-resource(/mcp)?)$ {
        if (\$scheme != https) { return 301 https://\$host\$request_uri; }
        limit_except GET POST { deny all; }
        limit_req zone=imap_mail_mcp_browser burst=30 nodelay;
        limit_req_status 429;
$proxy
        proxy_read_timeout 60s;
        client_max_body_size 64k;
    }

    location ~ "^/upload/[A-Za-z0-9_-]{43}(/[0-9a-f]{16})?$" {
        if (\$scheme != https) { return 301 https://\$host\$request_uri; }
        limit_except GET POST DELETE { deny all; }
        limit_req zone=imap_mail_mcp_browser burst=30 nodelay;
        limit_req_status 429;
$proxy
        proxy_request_buffering off;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
        client_max_body_size 26m;
    }

    # Plesk's own locations (web statistics and the like) are prefix or later regex ones: this one wins over them.
    location ~ ^/(?!\.well-known/acme-challenge/) {
        if (\$scheme != https) { return 301 https://\$host\$request_uri; }
        return 404;
    }

NGINX;
    }
}
