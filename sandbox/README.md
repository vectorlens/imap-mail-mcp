# Sandbox: a Plesk mail server in Docker

## What it reproduces

The sandbox reproduces a typical Plesk Obsidian mail server.

**Dovecot 2.4.5** (the same version as `plesk-dovecot`, x86_64 under Rosetta):
- the `INBOX.` namespace with the `.` separator, `mailbox_list_utf8`, special folders `Sent`/`Drafts`/`Trash`/`Spam`;
- `userdb sql` with a query on `userdb.db` (WAL) as in Plesk, Maildir in `/var/qmail/mailnames/<domain>/<mailbox>`, `popuser` uid 30;
- `auth` runs as root, password cache off;
- the same CAPABILITY before and after login;
- `conf.d` with a file in place of Plesk's files and `60-imap-mail-mcp.conf` from `deploy/`.

Plesk checks passwords with its own `passdb plesk` driver; here a password file replaces it.

**Postfix:**
- `mynetworks` empty, so relaying, also from localhost, only after SMTP AUTH;
- SMTP AUTH through Cyrus SASL with a separate mailbox password database, like `auxprop plesk`, so Dovecot's master user does not work in SMTP;
- no check that the sender matches the login;
- ports 25 and 465;
- local delivery over LMTP. Plesk has its `plesk_virtual` pipe for this, with the same effect.

**Mailboxes** (`mail/seed/profile.tsv`, a synthetic profile of an invented outdoor-gear retailer):
- 24 mailboxes of the `example.com` domain (people, shared desks such as `support@` and `shop@`, and a former employee's mailbox) and about 200 folders with subscriptions, including nested, unsubscribed and empty ones;
- folder names in German and Spanish (`INBOX.Payroll – Gehälter`, `INBOX.Pingüino Ñandú`), one with `&` (`INBOX.Key accounts.Clubs & Schools`) and `INBOX.Archive.Press kit ` with a trailing space;
- Gmail imports under INBOX, German in `office@` (`INBOX.[Gmail].Papierkorb`, `INBOX.[Gmail].Gesendet`) and Spanish in `hannah.kim@` (`INBOX.[Gmail].Papelera` with tens of thousands of messages in the profile);
- a few synthetic messages in every folder, with the same share of unread ones;
- Thunderbird's flags and keywords (`NonJunk`, `Junk`, `$Forwarded`, `\Answered`);
- plus test messages in `mail/seed/seed.py`: a thread with a reply in Sent, a PDF invoice, Word, Excel, CSV, an image, ISO-8859-2 (Czech), HTML, a draft from Thunderbird.

Test passwords are in `mail/seed/accounts.json`; the other mailboxes have the password `Test-<mailbox>-2026`.

**The outside world:**
- Mailpit receives mail for `odbiorca.test` (API on `127.0.0.1:8025`);
- nginx with TLS in front of the service, with the additional directives from `deploy/nginx/vhost_nginx.conf` and a default location as in Plesk.

## Commands

```bash
cd sandbox && docker compose up -d --build mail mailpit
```

```bash
docker compose exec -T mail python3 /seed/seed.py reset
```

A reset restores the mailboxes from a snapshot (a few seconds). The snapshot rebuilds itself after a change to `seed.py`, `profile.tsv` or `accounts.json`.

```bash
docker compose exec -T mail python3 /seed/seed.py password support New-Password-1
```

The tests (`uv run pytest` in the root folder) start the containers and reset the mailboxes themselves. The e2e test builds the app container and nginx (`https://localhost:8443`, CA in `.state/certs/ca.pem` from `certs.sh`).

## Measuring search

```bash
docker compose exec -T mail python3 /seed/seed.py large big.support 40000 7 524288
```

```bash
cd .. && .venv/bin/python sandbox/measure_search.py
```

The first command takes a few GB and runs for a few minutes. The next reset before the tests removes this mailbox.

## Deployment rehearsal

`rehearsal/` is the mail image run by systemd, without the master user, with an `admin` account and sudo: a server before deployment. The `deploy/` scripts run on it exactly as on a server:

```bash
docker build --platform linux/amd64 -t imap-mail-mcp-rehearsal sandbox/rehearsal
```

```bash
docker run -d --name mailmcp-rehearsal --platform linux/amd64 --privileged --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw -v mailmcp-rehearsal-containers:/var/lib/containers -v "$PWD/sandbox/mail/seed:/seed:ro" imap-mail-mcp-rehearsal
```

```bash
docker exec mailmcp-rehearsal python3 /seed/seed.py reset --rebuild
```

The rehearsal server pulls the image from GHCR as a real server does. It needs Podman:

```bash
docker exec mailmcp-rehearsal dnf -y -q install podman runc
```

x86 emulation on a Mac runs neither `crun` nor seccomp filters, so on the rehearsal server only, Podman gets `runc` without seccomp (a real server keeps the defaults):

```bash
docker exec mailmcp-rehearsal bash -c 'printf "[containers]\nseccomp_profile = \"unconfined\"\n[engine]\nruntime = \"runc\"\n" > /etc/containers/containers.conf.d/rehearsal.conf'
```

A private copy of the image needs a GHCR login (a token with `read:packages`, here the `gh` token); the public image needs none:

```bash
gh auth token | docker exec -i mailmcp-rehearsal podman login ghcr.io --username "$(gh api user --jq .login)" --password-stdin --authfile /etc/containers/auth-imap-mail-mcp.json
```

```bash
docker exec -i -u admin mailmcp-rehearsal sudo TAG=main SITE=mcp.example.com DOMAIN=example.com bash -s < deploy/install.sh
```

```bash
docker exec -i -u admin mailmcp-rehearsal sudo TEST_MAILBOX=office@example.com bash -s < deploy/dovecot-master.sh
```

```bash
docker exec -i -u admin mailmcp-rehearsal sudo TEST_MAILBOX=office@example.com bash -s < deploy/verify.sh
```

```bash
docker exec -i mailmcp-rehearsal podman exec -i imap-mail-mcp python - < sandbox/rehearsal/smoke.py
```

`smoke.py` goes through the OAuth sign-in, a search, sending from `shop@` through the `support@` account and a draft on the installed service. It needs an access file that gives `zoe.adams@` and `support@` access to mailboxes (e.g. a copy of `sandbox/access/access.toml` in `/etc/imap-mail-mcp/access.toml`).
