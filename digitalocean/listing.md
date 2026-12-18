# IMAP Mail MCP: DigitalOcean Marketplace listing

## Name

IMAP Mail MCP

## Summary

Your own mail connector for Claude and ChatGPT on your Droplet. Your team reads, searches and drafts mail from your
current mail provider through the assistant; mail passes only between your Droplet and your provider.

## Description

IMAP Mail MCP is a remote MCP server (streamable HTTP with OAuth 2.1) that connects AI assistants to mailboxes at
any IMAP/SMTP provider: hosting companies, Google Workspace, Gmail and Fastmail with an app password, and others. This 1-Click runs
it on a Droplet you own, so mail and passwords go only between your Droplet and your mail provider.

- Each person signs in with their own mailbox address and its password; the connector checks it with an IMAP and an
  SMTP login. A connection opens only that one mailbox.
- Only the mail domains you list at setup can sign in.
- Tools: list folders; search by sender, recipient, subject, body text, dates, flags and attachments; read messages
  and threads; extract text from attachments (PDF, Word, Excel, CSV, HTML, forwarded mail); save drafts; propose
  send, move, delete and mark actions. Every change is previewed and needs an explicit confirmation. Reading never
  marks mail as read.
- Encrypted connections to the mail provider only (IMAP 993 or 143 with STARTTLS, SMTP 465 or 587 with STARTTLS),
  with certificates checked.
- Microsoft mailboxes (Outlook.com, Hotmail, Live, Microsoft 365) are not supported.

On the Droplet: the connector in Docker, listening on the loopback interface only, behind Caddy with an automatic
Let's Encrypt certificate; the ufw firewall open on ports 22, 80 and 443 only; unattended security upgrades; log
files kept 14 days; a daily backup of the connector's database kept 7 days on the Droplet.

IMAP Mail MCP is built and supported by VECTORLENS, not by DigitalOcean.

## Getting started

You need a domain name for the connector, such as `mcp.example.com`.

1. Create the Droplet from this 1-Click. 1 GB of memory is enough.
2. At your DNS provider, point an A record for the connector's name to the Droplet's IPv4 address.
3. Log in as root over SSH: `ssh root@your_droplet_ip`. The setup starts by itself and asks three questions:
   - the connector's address, e.g. `mcp.example.com` (it waits until the A record points to the Droplet);
   - the mail domains whose mailboxes may sign in, e.g. `example.com`;
   - the time zone, e.g. `Europe/Warsaw`.
4. It gets the HTTPS certificate, starts the connector and prints the MCP server URL with an "Add to Claude" link
   that opens Claude's "Add custom connector" dialog filled in. Open it, click Add, then Connect, and sign in with
   your mailbox address and password (an app password where your provider uses them). On Claude Team and Enterprise
   plans an owner adds the connector once for everyone; the setup prints that link too.
5. ChatGPT, on plans with developer mode: Settings > Apps > Advanced settings, turn on Developer mode; then Create
   app with the MCP server URL and OAuth authentication.

Creating the Droplet through the API or with user data: run the setup without questions, e.g.

```bash
#!/bin/bash
systemd-run --unit imap-mail-mcp-setup \
  --setenv=CONNECTOR_DOMAIN=mcp.example.com \
  --setenv=MAIL_DOMAINS=example.com \
  --setenv=TIME_ZONE=Europe/Warsaw \
  /opt/imap-mail-mcp/setup.sh --non-interactive
```

It waits up to an hour for the A record; follow it with `journalctl -fu imap-mail-mcp-setup`.

On the Droplet:

- `imap-mail-mcp-setup`: change the address, mail domains or time zone (connections and secrets stay).
- `imap-mail-mcp-update`: move the connector to the latest version; it goes back by itself if the new one does not
  start.
- `imap-mail-mcp connections`, `imap-mail-mcp revoke <address>`: who is connected; close an account's connections.
- Settings: `/etc/imap-mail-mcp/env`. Logs: `/var/log/imap-mail-mcp`. Backups: `/var/backups/imap-mail-mcp`; turn on
  DigitalOcean Droplet backups to keep copies off the Droplet.

## Software included

| Software | Version | License |
|---|---|---|
| IMAP Mail MCP (community edition) | the release baked into the image | [AGPL-3.0](https://www.gnu.org/licenses/agpl-3.0.html) |
| Caddy | 2.11.9 | [Apache 2.0](https://github.com/caddyserver/caddy/blob/master/LICENSE) |
| Docker Engine (Ubuntu `docker.io`) | 29.1.3 | [Apache 2.0](https://github.com/moby/moby/blob/master/LICENSE) |
| Docker Compose (Ubuntu `docker-compose-v2`) | 2.40.3 | [Apache 2.0](https://github.com/docker/compose/blob/main/LICENSE) |
| Ubuntu | 24.04 LTS | [Various](https://ubuntu.com/legal/intellectual-property-policy) |

## Support

https://vectorlens.ai
