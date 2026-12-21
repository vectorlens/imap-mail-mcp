# IMAP Mail MCP: agent instructions

A remote MCP server that gives AI assistants access to IMAP/SMTP mailboxes, running next to Dovecot and Postfix
(e.g. on a Plesk server). See [README.md](README.md) for what it does and [sandbox/README.md](sandbox/README.md) for
the test environment.

## Commands

```bash
uv sync                               # install dependencies (CI: uv sync --frozen)
uv run ruff check src tests           # lint
uv run ruff format src tests          # format (CI: --check)
uv run mypy src tests                 # type check (strict)
uv run pytest                         # tests; start the Docker sandbox themselves
```

The sandbox (Dovecot 2.4.5, Postfix, Mailpit, nginx) runs in Docker:

```bash
cd sandbox && docker compose up -d --build mail mailpit
docker compose exec -T mail python3 /seed/seed.py reset
```

The DigitalOcean 1-Click image (`digitalocean/`) is checked without DigitalOcean:

```bash
cd digitalocean && packer init imap-mail-mcp.pkr.hcl && packer validate -var do_token=x -var connector_version=0.0.0 imap-mail-mcp.pkr.hcl
digitalocean/tests/lima.sh            # build, image check, first boot, e2e, update, reboot in an Ubuntu 24.04 VM
```

## Rules

- No customer data in the repository: no company names, real mailbox addresses, personal names, server addresses or
  host names, and no statements about any particular server's state.
- Examples and test data use `example.com` (the sandbox's mail domain) and `.test` domains for everything else.
- Tests run against the sandbox with real Dovecot and Postfix; no mocks.
- `src/imap_mail_mcp/ee/` is the team edition under a commercial license; everything else is AGPL-3.0. The
  community edition must work without `ee/`: core code reaches it only through `edition.load_edition`, and team
  features (other mailboxes, groups, `"*"`, approvals, files from the computer or the chat) go into `ee/`. The core
  keeps their interfaces and what the community edition answers (`edition.py`, `files.py`), so the tool list is the
  same in both editions.
- Two modes (`MAILMCP_MODE`): `local` (the default; next to the company's Dovecot, master user, access file, team
  edition) and `remote` (a hosted connector for any provider; each sign-in opens only its own mailbox with its own
  login). Local-only settings live in `Settings.local`, which is None in remote mode; keep local mode's behaviour
  unchanged when changing remote mode, and test both against the sandbox.
- Configuration is read from `MAILMCP_*` environment variables (`src/imap_mail_mcp/config.py`); keep the table in
  README.md in step with it.
- `plesk/` is the Plesk extension. Check it with `php plesk/test/page_test.php`, `php -l` on its PHP files and
  `shellcheck -S warning plesk/sbin/connector plesk/build/*.sh plesk/test/*.sh`; install tests in Docker:
  `plesk/build/package.sh`, then `plesk/test/systemd.sh`, `plesk/test/plesk.sh` and `plesk/test/dovecot23.sh`. On a
  Mac never run Plesk's image (or any systemd image) with `--privileged`: its systemd-binfmt unregisters Docker
  Desktop's x86 emulation for every container; the test scripts run without it.
- Commits carry no AI attribution (no `Co-Authored-By` trailers or generated-by footers).
