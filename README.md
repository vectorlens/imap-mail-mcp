# IMAP Mail MCP

**Email MCP server for Claude and ChatGPT: connect any IMAP mailbox.** Ask about your mail in plain words: what
needs an answer this week, which invoices came in last month, what a thread decided. IMAP Mail finds messages, reads
whole threads and attachments (PDF, Word, Excel), saves reply drafts in your mailbox with files from your computer
or phone, and sends, moves, deletes or marks mail only after you approve a preview. It works with mailboxes at hosting companies, on cPanel and Plesk
servers, iCloud, Yahoo, Gmail and Google Workspace (with an app password) and most other IMAP/SMTP providers.

Three ways to use it:

- **Hosted, for one mailbox:** add `https://imap.vectorlens.ai/mcp` as a connector in Claude or ChatGPT and sign
  in with your mailbox. Setup and guides: [vectorlens.ai/en/imap-mail](https://vectorlens.ai/en/imap-mail/).
- **On your company's mail server:** the Plesk extension or the Docker image runs next to Dovecot and Postfix, so
  passwords and mail stay on your server. The team edition adds shared mailboxes and approvals
  ([Editions](#editions)).
- **On any server, for any provider:** run the Docker image in remote mode ([Remote mode](#remote-mode-any-imapsmtp-provider)),
  for example on a DigitalOcean droplet (`digitalocean/`).

Microsoft mailboxes (Outlook.com, Hotmail, Microsoft 365) are not supported.

## Local mode (on the mail server)

A remote MCP server (streamable HTTP with OAuth 2.1) that gives Claude and ChatGPT access to company mailboxes on
your own IMAP/SMTP server. It runs next to Dovecot and Postfix on the mail server itself, for example a Plesk server,
and opens mailboxes through a Dovecot master user that only works from the server itself.

### What it does

- People sign in with their mailbox address and its password; Dovecot checks the password. An access file
  (`access.toml`) lists the accounts that may connect, or with `everyone_own_mailbox = true` lets every mailbox on
  the server connect to its own mailbox; changes take effect on the next request. In the community edition each
  account opens its own mailbox; the team edition adds others (see [Editions](#editions)).
- Tools: list mailboxes and folders, search (sender, recipient, subject, headers, body text, dates, flags,
  attachments; one mailbox, several or all), read messages and threads, extract text from attachments (PDF, Word,
  Excel, CSV, HTML, forwarded mail; images as images), save drafts, and propose send, move, delete and mark actions.
  Drafts and messages take attachments from other messages and, in the team edition, files from outside the mailbox
  ([Files from the computer or the chat](#files-from-the-computer-or-the-chat)).
  Every change is a preview and then `mail_apply` with the preview's change text, which the person reads and
  approves in their AI app's own approval window; the server applies only that exact text. Reading never marks
  mail as read.
- Mail is sent through the local Postfix with the signed-in person's own SMTP login, with a copy in their Sent
  folder. Per-mailbox send limits apply.
- Mail content reaches the model as data inside per-response fenced markers, with hidden HTML text, invisible
  characters and Markdown images removed.
- Attachment text is extracted in a separate, resource-limited process that gets none of the service's secrets.
- Removing an account from the access file or changing its mailbox password closes its connections.
- Every tool call is written to an audit log (account, tool, result, time; no content).
- Times are shown and written (tool results, quote lines, the Date header) in the zone of the browser that signed in,
  with their offset; the sign-in page sends it. Without one, and for the administrator, `MAILMCP_TIMEZONE`.

The defaults admit Claude and ChatGPT: OAuth redirect hosts `claude.ai`, `claude.com` and `chatgpt.com` (plus
loopback). Claude comes as a public client (PKCE) through its Client ID Metadata Document or registration; ChatGPT
through its document (`https://chatgpt.com/oauth/client.json`) with a `private_key_jwt` client assertion signed by a
key from its `jwks_uri`, or as a public client. The nginx directives in `deploy/` allow the API only from Anthropic's
outbound addresses (local mode).

The Plesk extension (`plesk/`) also admits ChatGPT (redirect host `chatgpt.com`, OpenAI's published connector
addresses in nginx).

Admin commands (inside the container, or `sudo imap-mail-mcp …` after `deploy/install.sh` or the Plesk extension):
`check`, `connections`, `pending`, `approve <account>`, `revoke <account>`, `feedback`, `audit`.

## Plesk extension

`plesk/` is the connector as a Plesk extension, for servers without Docker: a ZIP with the extension's page and a
self-contained program for x86_64 Linux (Python from python-build-standalone with the locked dependencies), run by
systemd with the same restrictions as the container. The administrator installs it and finishes on one page:

```bash
plesk bin extension -i imap-mail-mcp-<version>-<release>.zip      # or --install-url <the release asset's URL>
```

The page's steps: the connector's address (a subdomain with a Let's Encrypt certificate, nginx in front with the API
open only to Claude's and ChatGPT's addresses), who sees which mailboxes (by default every mailbox of every mail
domain on the server, each person their own; shared mailboxes with the team edition's key), "Add to Claude", the
first question, and approving waiting connections. Root work goes through `plesk/sbin/connector`; removing the
extension removes everything it added. See [plesk/test/](plesk/test) for the install tests and
`.github/workflows/plesk.yml` for the release build.

## Remote mode (any IMAP/SMTP provider)

With `MAILMCP_MODE=remote` the connector runs as a hosted service for mailboxes at any provider (hosting companies,
Fastmail and Gmail with an app password and so on), much like adding an account in Thunderbird. The default,
`MAILMCP_MODE=local`, is everything described above.

- A person signs in with a mailbox address and its password. The connector finds the servers in Thunderbird's order
  (the domain's autoconfig file, Mozilla's ISPDB, ISPDB for the provider behind the domain's MX, known mail
  services resold by hosting companies (GoDaddy, Namecheap, Titan, Hostinger, Rackspace) by their MX, RFC 6186 SRV
  records, the MX host itself answering IMAP and SMTP with a certificate for its name, as on hosting companies' shared
  servers, then guesses such as `imap.<domain>` that answer with TLS; about 20 seconds at most), or the person types
  them into "Server settings" on the same page. The password is checked with an IMAP login and an SMTP login.
- `MAILMCP_REMOTE_DOMAINS` limits sign-ins to some mail domains (a self-hosted server for one company); other
  addresses are refused on the sign-in page before any lookup.
- The root serves a page (`/`: what it does, "Add to Claude", the ChatGPT steps) and the icon (`/icon.png`,
  `/icon.svg`, `/favicon.ico`). `MAILMCP_SITE_DIR` replaces the page with the operator's own: `index.html` at `/`
  and any other `name.html` at `/name`, with `__PUBLIC_HOST__` replaced by the instance's host. A `privacy.html` and
  a `terms.html` are named in the OAuth metadata, which directories read. Local mode keeps a bare root.
- Retention: a message waiting to be sent leaves its preview once sent or expired, and the preview keeps no text;
  previews, the audit log and closed connections are deleted after 30 days, reports after a year; uploaded files 24
  hours after their upload link was made.
- A connection opens only that one mailbox, always with the person's own login. There is no master user, access
  file, mailbox list or approval, and no fixed mail server; a team edition key (`MAILMCP_LICENSE_KEY`) adds only
  files from the computer or the chat.
- Stored, in the service's SQLite file: per mailbox the address, login name and IMAP and SMTP servers; per connection
  the password it signed in with (encrypted with `MAILMCP_SECRET_KEY`), so Claude and ChatGPT can each use their own
  app password; server settings found for a domain (for a day; never settings a person typed in). Mail is not
  stored. A connection whose tokens have all expired or been revoked is closed and its password wiped, like every
  closed connection's; the servers of a mailbox no open connection uses are deleted after an hour.
- A password the provider no longer accepts closes only the connection that signed in with it (within about ten
  minutes, as logged-in connections are reused that long), and the person signs in again there. Temporary refusals
  (`[UNAVAILABLE]`, `[LIMIT]`, `[INUSE]`, `[SERVERBUG]`) and network errors close nothing.
- Limits: one mailbox per sign-in; encrypted connections only (IMAP 993 SSL or 143 STARTTLS, SMTP 465 SSL or 587
  STARTTLS), to servers on public addresses, with certificates verified for the server's name; Microsoft mailboxes
  (Outlook.com, Hotmail, Live, Microsoft 365) are not supported, nor Proton Mail (it needs Proton Mail Bridge). A
  refusal saying IMAP or SMTP access is turned off for the mailbox is passed on with how to turn it on. Failed sign-ins are limited per account, per
  browser address and per mail domain, so that providers do not block the service's address.
- Sent mail: providers that file messages sent over SMTP into Sent themselves (such as Gmail) keep their one copy;
  otherwise the connector adds it, as in local mode.
- `mail_send_feedback` reports are stored only (`imap-mail-mcp feedback` lists them) and not mailed, since they would
  go out from the person's own mailbox; `MAILMCP_FEEDBACK_TO` is not used.

## Files from the computer or the chat

Team edition, in both modes. AI apps do not hand a file from the conversation to a custom connector, so the
connector takes files two ways:

- **Upload link** (any AI app): `mail_get_upload_link` gives the assistant a link to `/upload/<token>`, which it
  shows in the conversation. The person drops files there from their computer or phone (up to 10 files, 25 MB
  together; the link takes uploads for two hours), says they are uploaded, and the assistant attaches them with
  `upload_id` to `mail_create_draft` or `mail_propose_send`. Only the account that asked for the link can attach its
  files. They are stored encrypted with `MAILMCP_SECRET_KEY` and deleted 24 hours after the link was made.
- **ChatGPT:** `mail_create_draft` and `mail_propose_send` declare `chat_files` as file parameters
  (`openai/fileParams`), the way ChatGPT apps receive files attached to the conversation: as temporary download
  links. The connector downloads them only from OpenAI's file hosts.

Behind nginx, `/upload/<token>` must reach the connector from browsers with bodies up to 26 MB
(`deploy/nginx/vhost_nginx.conf` and the Plesk extension do this). In the community edition the assistant is told
what it takes and offers attachments from other messages, or a draft the person completes in their mail app.

## Editions

- **Community** (AGPL-3.0, everything outside `src/imap_mail_mcp/ee/`): every account listed in the access file
  opens its own mailbox, with all tools.
- **Team** (`src/imap_mail_mcp/ee/`, [commercial license](src/imap_mail_mcp/ee/LICENSE)): an account may open other
  mailboxes, groups of mailboxes or all of them (`"*"`), and connections that open more than their own mailbox wait
  for an administrator's approval (a signed link by mail, or the `approve` command). Drafts and messages take files
  from the person's computer or phone, or from the chat in ChatGPT
  ([Files from the computer or the chat](#files-from-the-computer-or-the-chat)), in local and remote mode. It runs
  when `MAILMCP_LICENSE_KEY` holds a valid key; the key is checked offline and nothing is sent anywhere. Without a
  key, or after it expires, the community edition runs and the same access file opens only own mailboxes.

`imap-mail-mcp check` shows which edition runs. Team edition license keys and deployment: [vectorlens.ai/en/contact](https://vectorlens.ai/en/contact/).

## Repository

- `src/imap_mail_mcp/`: the server (MCP Python SDK 2.3.0).
- `tests/`: tests against the Docker sandbox, without mocks.
- `sandbox/`: Dovecot 2.4.5, Postfix, Mailpit and nginx in Docker, laid out as on a Plesk server, with synthetic
  mailboxes. See [sandbox/README.md](sandbox/README.md).
- `deploy/`: scripts that install the container image on a Plesk server with Podman (systemd unit, Dovecot master
  user, nginx site directives, fail2ban jail, checks).
- `digitalocean/`: the DigitalOcean Marketplace 1-Click image (remote mode on a customer's droplet): Packer
  template, provisioning and first-login setup, listing text, and a local end-to-end test in a Lima VM.
- `plesk/`: the Plesk extension (PHP page, `sbin/connector` for root work, build scripts and install tests);
  `.github/workflows/plesk.yml` builds its ZIP and attaches it to releases.
- `Dockerfile` and `.github/workflows/image.yml`: CI runs the tests and publishes the image to
  `ghcr.io/vectorlens/imap-mail-mcp`.

## Development

Requires [uv](https://docs.astral.sh/uv/) and Docker.

```bash
uv sync
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src tests
uv run pytest
```

`pytest` starts the sandbox containers itself (the first run builds the mail image) and resets the mailboxes before
the tests. To run the sandbox by hand:

```bash
cd sandbox && docker compose up -d --build mail mailpit
docker compose exec -T mail python3 /seed/seed.py reset
```

## Configuration

Environment variables (on a server: `/etc/imap-mail-mcp/env`, written by `deploy/install.sh` or the Plesk extension).

| Variable | Default | Meaning |
|---|---|---|
| `MAILMCP_MODE` | `local` | `local` (next to the company's Dovecot) or `remote` (any provider, see [Remote mode](#remote-mode-any-imapsmtp-provider)) |
| `MAILMCP_PUBLIC_URL` | required | Public base URL, e.g. `https://mcp.example.com`; the MCP endpoint is `/mcp` |
| `MAILMCP_SECRET_KEY` | required | At least 32 characters; encrypts stored mailbox passwords and uploaded files, and signs links |
| `MAILMCP_DOMAIN` | required (local) | Mail domain whose mailboxes the connector opens, e.g. `example.com`; `*` for every mail domain on the server (needs `MAILMCP_MAILBOX_DB`) |
| `MAILMCP_MASTER_PASSWORD` | required (local) | Password of the Dovecot master user |
| `MAILMCP_MASTER_USER` | `imap-mail-mcp` | Local: Dovecot master user name (login form `mailbox*master`) |
| `MAILMCP_IMAP_HOST`, `MAILMCP_IMAP_PORT` | `127.0.0.1`, `143` | Local: IMAP server |
| `MAILMCP_IMAP_SECURITY` | `none` | Local: `none`, `starttls` or `ssl` |
| `MAILMCP_SMTP_HOST`, `MAILMCP_SMTP_PORT` | `127.0.0.1`, `465` | Local: SMTP server |
| `MAILMCP_SMTP_SECURITY` | `ssl` | Local: `none`, `starttls` or `ssl` |
| `MAILMCP_TLS_VERIFY` | `1` | `0` skips certificate verification (sandbox and tests only) |
| `MAILMCP_REMOTE_ALLOW_PRIVATE` | `0` | Remote: `1` lets the connector reach mail servers on non-public addresses (sandbox and tests only) |
| `MAILMCP_ACCESS_FILE` | `/etc/imap-mail-mcp/access.toml` | Local: access file; example: [deploy/access.toml](deploy/access.toml) |
| `MAILMCP_MAILBOX_DB` | `/var/lib/plesk/mail/userdb/userdb.db` | Local: Plesk's mailbox list (read-only); empty disables it |
| `MAILMCP_STATE_DIR` | `/var/lib/imap-mail-mcp` | Service state (SQLite) |
| `MAILMCP_FEEDBACK_TO` | none | Local: address that receives `mail_send_feedback` reports (they are stored in both modes) |
| `MAILMCP_LICENSE_KEY` | none | Team edition license key (local: other mailboxes, approvals, file uploads; remote: file uploads); without it the community edition runs |
| `MAILMCP_APPROVER` | `MAILMCP_FEEDBACK_TO` | Local: address that receives approval requests for new connections |
| `MAILMCP_REQUIRE_APPROVAL` | `1` | Local: `0` turns off approval of new connections |
| `MAILMCP_REDIRECT_HOSTS` | `claude.ai,claude.com,chatgpt.com` | Hosts allowed in OAuth client redirect URIs and client metadata documents (loopback is always allowed) |
| `MAILMCP_TIMEZONE` | `UTC` | IANA zone for connections whose browser sent none, and for admin output |
| `MAILMCP_REMOTE_DOMAINS` | none (any) | Remote: comma-separated mail domains people may sign in with |
| `MAILMCP_SITE_DIR` | none | Remote: a directory of the operator's own pages (`index.html`, `privacy.html`, `terms.html`) |
| `MAILMCP_OPENAI_APPS_CHALLENGE` | none | Remote: the domain verification token from OpenAI's plugin portal, served at `/.well-known/openai-apps-challenge` |
| `MAILMCP_LOG_DIR` | none | Directory for `imap-mail-mcp.log`, rotated at midnight UTC, 14 days kept; unset: stderr only |
| `MAILMCP_SEND_PER_HOUR`, `MAILMCP_SEND_PER_DAY` | `30`, `200` | Messages one mailbox may send through the connector |
| `MAILMCP_PERMANENT_DELETE` | `0` | `1` allows deleting for good; otherwise delete moves to Trash |
| `HOST`, `PORT` | `127.0.0.1`, `8765` | Listen address |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Proxies trusted for `X-Forwarded-*` headers |

## License

GNU Affero General Public License v3.0 (AGPL-3.0), except `src/imap_mail_mcp/ee/`, which is under the
[IMAP Mail MCP Commercial License](src/imap_mail_mcp/ee/LICENSE).
