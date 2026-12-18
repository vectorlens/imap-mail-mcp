"""Reports about the connector itself, written by the person's assistant: a missing capability, a wrong result.

Hourly limits, contact details cut out of the text. Each report is stored (`imap-mail-mcp feedback` lists them). In
local mode, when MAILMCP_FEEDBACK_TO is set, it is also mailed there from the reporting person's own mailbox (their
SMTP login), so a reply reaches them directly; no copy goes to their Sent folder. Remote mode builds this without an
inbox: a report would otherwise go out from a private mailbox at some provider, with a copy in its Sent folder.
"""

import logging
import re
import time
from datetime import datetime
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime, make_msgid
from typing import Literal

import anyio.to_thread
from pydantic import BaseModel

from imap_mail_mcp.accounts import Grant
from imap_mail_mcp.compose import Sender
from imap_mail_mcp.mail import MailError
from imap_mail_mcp.store import Store

log = logging.getLogger(__name__)

HOURLY_LIMIT = 10
HOURLY_LIMIT_EVERYONE = 50
MIN_LENGTH = 10

Category = Literal["missing_capability", "wrong_result", "error", "confusing", "request"]
LABELS: dict[str, str] = {
    "missing_capability": "missing capability",
    "wrong_result": "wrong result",
    "error": "error",
    "confusing": "confusing",
    "request": "remark from the person",
}

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<![\d+])(?:(?:\+|00)48[\s-]?)?\d{3}(?:[\s-]?\d{3}){2}(?!\d)")


def without_contact_details(text: str) -> str:
    """The assistant is asked to leave people out; an address or a phone number that slips through is not kept."""
    return _PHONE.sub("[phone]", _EMAIL.sub("[e-mail]", text))


def printable(text: str) -> str:
    return "".join(char for char in text if char in "\n\t" or char.isprintable()).strip()


class Receipt(BaseModel):
    received: bool
    number: int | None = None
    note: str


class Feedback:
    def __init__(self, store: Store, sender: Sender, inbox: str | None):
        self._store = store
        self._sender = sender
        self._inbox = inbox

    async def record(self, grant: Grant, password: str, category: Category, message: str, tool: str | None) -> Receipt:
        text = without_contact_details(printable(message))
        if len(text) < MIN_LENGTH:
            raise MailError(f"message needs at least {MIN_LENGTH} characters that describe the problem")
        since = time.time() - 3600
        with self._store.transaction() as db:
            counts = db.execute(
                "select sum(account = ?) as own, count(*) as everyone from feedback where created_at > ?",
                (grant.account, since),
            ).fetchone()
            if (counts["own"] or 0) >= HOURLY_LIMIT or counts["everyone"] >= HOURLY_LIMIT_EVERYONE:
                return Receipt(received=False, note="The limit of reports for this hour is used up; nothing was saved.")
            cursor = db.execute(
                "insert into feedback (account, client_id, category, tool, message, created_at)"
                " values (?, ?, ?, ?, ?, ?)",
                (grant.account, grant.client_id, category, tool, text, time.time()),
            )
        number = int(cursor.lastrowid or 0)
        if self._inbox:
            await anyio.to_thread.run_sync(self._notify, grant, password, number, category, text, tool)
        return Receipt(
            received=True,
            number=number,
            note=f"Report #{number} was saved for the connector's maintainers. They read reports later "
            "and do not answer in this conversation.",
        )

    def _notify(self, grant: Grant, password: str, number: int, category: str, text: str, tool: str | None) -> None:
        assert self._inbox is not None
        message = EmailMessage()
        message["From"] = grant.account
        message["To"] = self._inbox
        message["Subject"] = f"IMAP Mail (MCP): report #{number} ({LABELS[category]})"
        message["Date"] = format_datetime(datetime.now(grant.zone))
        message["Message-ID"] = make_msgid(domain=grant.account.split("@")[1])
        message.set_content(
            f"Kind: {LABELS[category]}\nTool: {tool or 'none'}\nAccount: {grant.account}\n\n{text}\n",
            charset="utf-8",
        )
        try:
            self._sender.send(
                self._sender.login_for(grant), password, grant.account, [self._inbox], message.as_bytes(policy=SMTP)
            )
        except MailError as error:
            # The report is stored; a mail problem must not turn it into a tool error.
            log.error("feedback #%d stored, notice not sent: %s", number, error)
