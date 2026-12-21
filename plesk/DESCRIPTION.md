Your server's mailboxes in Claude and ChatGPT.

IMAP Mail MCP connects the mailboxes hosted on this Plesk server to AI assistants. Each person adds the connector in
their own Claude (or ChatGPT) and signs in with their mailbox address and its password. The assistant can then search
and read their mail, extract text from attachments, prepare drafts and replies with files from the person's computer or
phone, and send, move or delete messages after the person confirms each change.

**Set up on one page**

1. The connector's address: a site with a Let's Encrypt certificate, created for you.
2. Who sees which mailboxes: by default, each person their own mailbox.
3. "Add to Claude": a link that opens Claude with the connector filled in.
4. The first question.

**How it works on the server**

- Runs on this server, next to Dovecot and Postfix, as its own systemd service with a read-only file system, no
  privileges, and memory and CPU limits. No Docker needed.
- Opens mailboxes through a Dovecot master user that works only from this server; every sign-in is checked by Dovecot.
- Only Claude's and ChatGPT's servers reach the connector's API; failed sign-ins are banned by fail2ban like failed mail
  logins.
- Mail is sent through the local Postfix with the person's own login. Nothing leaves the server except what the person
  asks their assistant to read.

**Editions**

The community edition (AGPL-3.0) gives every person their own mailbox. The team edition adds shared mailboxes
(office@, sales@) with approval of new connections, and files from the person's computer or phone attached to
messages; it is enabled with a license key that is checked offline.

Requirements: Plesk Obsidian on Linux (x86_64) with Dovecot. Courier-IMAP is not supported.
