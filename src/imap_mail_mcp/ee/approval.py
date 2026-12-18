"""Team edition: an administrator approves every new connection that opens more than its own mailbox.

A mailbox password can be guessed or phished, and anyone with Claude can add this connector, so signing in is not
enough: the connection waits until the administrator approves it. The administrator gets a mail (sent from the
connecting mailbox, as feedback is) with what is known about the sign-in and a signed link to a page with
"Approve" and "Reject". Opening the link changes nothing (mail scanners open links); only the page's buttons do.
The link works for LINK_TTL; after that `imap-mail-mcp approve <account>` on the server does the same.

An account that opens only its own mailbox needs no approval: its password opens the same in Thunderbird. Such a
connection ends when the account gets more mailboxes (Accounts.revoke_removed), and the next one asks.
"""

import logging
import time
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime, make_msgid
from urllib.parse import urlencode

import anyio.to_thread

from imap_mail_mcp.accounts import Accounts, Connection, Grant
from imap_mail_mcp.compose import Sender
from imap_mail_mcp.crypto import SecretBox
from imap_mail_mcp.mail import MailError

log = logging.getLogger(__name__)

LINK_TTL = 24 * 3600


@dataclass(frozen=True)
class Link:
    grant_id: str
    expires: int
    signature: str


class Approvals:
    def __init__(self, accounts: Accounts, box: SecretBox, sender: Sender, approver: str | None, public_url: str):
        self._accounts = accounts
        self._box = box
        self._sender = sender
        self._approver = approver
        self._public_url = public_url

    def link(self, grant_id: str, now: float | None = None) -> Link:
        expires = int((now or time.time()) + LINK_TTL)
        return Link(grant_id, expires, self._box.sign(f"approve:{grant_id}:{expires}"))

    def url(self, link: Link) -> str:
        query = urlencode({"g": link.grant_id, "e": link.expires, "s": link.signature})
        return f"{self._public_url}/approve?{query}"

    def check(self, grant_id: str, expires: str, signature: str) -> Connection | None:
        """The connection a link names, when the link is genuine and still valid."""
        if not expires.isdigit() or int(expires) < time.time():
            return None
        if not self._box.verify(f"approve:{grant_id}:{expires}", signature):
            return None
        return self._accounts.connection(grant_id)

    async def ask(self, grant: Grant, password: str, client: str, remote: str, user_agent: str | None) -> None:
        if not self._approver:
            log.warning(
                "grant %s waits for approval; no MAILMCP_APPROVER to mail, use: imap-mail-mcp approve", grant.id
            )
            return
        await anyio.to_thread.run_sync(self._mail, grant, password, client, remote, user_agent)

    def _mail(self, grant: Grant, password: str, client: str, remote: str, user_agent: str | None) -> None:
        assert self._approver is not None
        link = self.link(grant.id)
        mailboxes = self._accounts.mailboxes(grant.account)
        shown = ", ".join(address.split("@")[0] for address in mailboxes[:8]) + (" …" if len(mailboxes) > 8 else "")
        # For the administrator: the service's own zone (MAILMCP_TIMEZONE), with its offset.
        zone = self._accounts.default_zone
        until = datetime.fromtimestamp(link.expires, zone).strftime("%Y-%m-%d %H:%M %z")
        message = EmailMessage()
        message["From"] = grant.account
        message["To"] = self._approver
        message["Subject"] = f"IMAP Mail (MCP): approve the connection of {grant.account}"
        message["Date"] = format_datetime(datetime.now(zone))
        message["Message-ID"] = make_msgid(domain=grant.account.split("@")[1])
        message.set_content(
            f"The account {grant.account} is connecting the mail connector to Claude and waits for approval.\n\n"
            f"When: {datetime.fromtimestamp(grant.created_at, zone).strftime('%Y-%m-%d %H:%M %z')}\n"
            f"Browser IP address: {remote}\n"
            f"Browser: {(user_agent or 'unknown')[:200]}\n"
            f"Client: {client}\n"
            f"Mailboxes: {len(mailboxes)} ({shown})\n\n"
            "If this is the right person and you expect this connection, open the link and click “Approve”:\n"
            f"{self.url(link)}\n\n"
            f"If not, click “Reject” there and change the password of {grant.account}.\n"
            f"The link works until {until}; after that, on the server: sudo imap-mail-mcp approve {grant.account}\n",
            charset="utf-8",
        )
        try:
            self._sender.send(
                self._sender.login_for(grant),
                password,
                grant.account,
                [self._approver],
                message.as_bytes(policy=SMTP),
            )
        except MailError as error:
            log.error("grant %s waits for approval; the request was not mailed: %s", grant.id, error)
        else:
            log.info("grant %s waits for approval; request mailed to %s", grant.id, self._approver)
