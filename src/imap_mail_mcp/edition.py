"""Which edition runs. The community edition is this repository's AGPL code: every account opens only its own
mailbox. The team edition (imap_mail_mcp.ee, under its own commercial license) adds other mailboxes, groups and
"*", with an administrator's approval for such connections, and runs only with a valid license key."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from imap_mail_mcp.access import Parser, parse_own
from imap_mail_mcp.accounts import Accounts, Connection, Grant
from imap_mail_mcp.compose import Sender
from imap_mail_mcp.crypto import SecretBox

log = logging.getLogger(__name__)


class ApprovalFlow(Protocol):
    def check(self, grant_id: str, expires: str, signature: str) -> Connection | None: ...

    async def ask(self, grant: Grant, password: str, client: str, remote: str, user_agent: str | None) -> None: ...


class NoApprovals:
    """In the community edition every account opens only its own mailbox, which needs no approval."""

    def check(self, grant_id: str, expires: str, signature: str) -> Connection | None:
        return None

    async def ask(self, grant: Grant, password: str, client: str, remote: str, user_agent: str | None) -> None:
        log.warning("grant %s waits for approval, which needs the team edition", grant.id)


ApprovalsFactory = Callable[[Accounts, SecretBox, Sender, str | None, str], ApprovalFlow]


def _no_approvals(accounts: Accounts, box: SecretBox, sender: Sender, approver: str | None, url: str) -> ApprovalFlow:
    return NoApprovals()


@dataclass(frozen=True)
class Edition:
    name: str
    parse_access: Parser
    approvals: ApprovalsFactory
    # One line for the log and `imap-mail-mcp check`.
    summary: str
    # When the edition's access rules change by themselves (the license's end), as a timestamp.
    valid_until: float | None = None


COMMUNITY = Edition(
    name="community",
    parse_access=parse_own,
    approvals=_no_approvals,
    summary="Community edition: every account opens only its own mailbox.",
)


def load_edition(license_key: str | None) -> Edition:
    if not license_key:
        return COMMUNITY
    from imap_mail_mcp.ee import team_edition

    return team_edition(license_key)
