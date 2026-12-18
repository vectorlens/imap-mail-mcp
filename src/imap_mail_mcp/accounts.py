"""Sign-in with a mailbox address and its password, and the grants that come out of it.

A grant ties one AI client (one connection in Claude or ChatGPT) to the account that signed in. It keeps the mailbox password
encrypted, and SMTP uses it to send as that person. Local mode: the address is one of the domain's; every tool call
checks the password against Dovecot again, so a changed password ends the grant at once, and taking an account out of
the access file stops its grants on the next request. Remote mode (imap_mail_mcp.remote): any address at any
provider, tied to the stored servers of that mailbox; the session's own login is the check.
"""

import logging
import re
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from typing import Literal
from zoneinfo import ZoneInfo

import anyio.to_thread

from imap_mail_mcp.access import AccessRules
from imap_mail_mcp.crypto import SecretBox
from imap_mail_mcp.mail import MailError, MailServer, MailServerUnavailable
from imap_mail_mcp.store import Store
from imap_mail_mcp.zones import UTC_ZONE, parse_zone

log = logging.getLogger(__name__)

FAILURE_WINDOW = 15 * 60
ACCOUNT_FAILURES = 5
ADDRESS_FAILURES = 20
# Remote mode: failed sign-ins to one mail domain from this service, whoever tries. The service is one IP address for
# many people; a provider that sees many failures from it may block it for everyone.
DOMAIN_FAILURES = 30
# Dovecot's auth_failure_delay (default 2 s): an account refused without asking Dovecot answers just as slowly.
FAILURE_DELAY = 2.0
REMOVED = "removed from the access file"
PENDING = (
    "This connection to {account} waits for the administrator's approval, requested when it was made. Nothing can "
    "be read or sent until then. Tell the person; after the approval the same connection works without signing in "
    "again."
)
WIDENED = "access widened beyond its own mailbox; connect again for the administrator's approval"
# approved_by of a connection that needed no approval: the account opens only its own mailbox, as Thunderbird does.
OWN_MAILBOX = "own mailbox only"


class LoginOutcome(Enum):
    OK = "ok"
    WRONG = "wrong"
    LIMITED = "limited"
    UNAVAILABLE = "unavailable"
    FOREIGN = "foreign"


_DOMAIN = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$")
Limit = Literal["account", "address", "domain"]


@dataclass(frozen=True)
class Grant:
    id: str
    account: str
    client_id: str
    created_at: float
    last_used_at: float | None
    approved: bool = True
    # Remote mode: the stored mailbox (servers, login, password) this grant opens.
    mailbox_id: int | None = None
    # Times this connection shows and writes: the signing-in browser's zone, else the service's.
    zone: ZoneInfo = UTC_ZONE


# What a closed connection keeps instead of its password (remote mode wipes them).
WIPED = ""

# The grant of the tool call being handled; set by the tools, read by remote sessions so that one call can open only
# its own grant's mailbox.
CALLER: ContextVar[Grant | None] = ContextVar("caller", default=None)


def shown_zone() -> ZoneInfo:
    """The zone of the connection whose tool call is being handled."""
    caller = CALLER.get()
    return caller.zone if caller is not None else UTC_ZONE


def domain_of(address: str) -> str:
    return address.rpartition("@")[2].lower()


@dataclass(frozen=True)
class Connection:
    """A connection as the administrator sees it before approving."""

    grant: Grant
    client: str
    remote: str | None
    user_agent: str | None
    revoked: bool


def printable(password: str) -> bool:
    """No line breaks or other control characters: they never belong to a mailbox password and must not reach
    the IMAP command line."""
    return not any(ord(char) < 32 or ord(char) == 127 for char in password)


class GrantEnded(Exception):
    """The grant no longer works; the message says why, for the person."""


class Accounts:
    def __init__(
        self,
        store: Store,
        box: SecretBox,
        server: MailServer | None,
        access: AccessRules,
        domain: str | None,
        default_zone: ZoneInfo = UTC_ZONE,
    ):
        """`server` and `domain` are local mode's (Dovecot, MAILMCP_DOMAIN); remote mode has neither.
        `default_zone` (MAILMCP_TIMEZONE) serves connections that sent no zone, and the administrator."""
        self.default_zone = default_zone
        self._store = store
        self._box = box
        self._server = server
        self._access = access
        self.domain = domain

    def normalise(self, address: str, account: str | None = None) -> str | None:
        """A mailbox address. A bare name belongs to `account`'s domain (signing in: the configured domain). Local
        mode accepts only the configured domain."""
        text = address.strip().lower()
        if "@" not in text:
            domain = domain_of(account) if account else self.domain
            if not domain:
                return None
            text = f"{text}@{domain}"
        local, _, host = text.partition("@")
        if not local or any(char.isspace() for char in local) or "@" in host:
            return None
        if self.domain is not None:
            return text if host == self.domain else None
        return text if _DOMAIN.match(host) else None

    def mailboxes(self, account: str) -> list[str]:
        return self._access.mailboxes(account)

    def allows(self, account: str, mailbox: str) -> bool:
        return self._access.allows(account, mailbox)

    def only_own_mailbox(self, account: str) -> bool:
        """The connector opens nothing more for this account than its own password opens in Thunderbird."""
        return self._access.only_own_mailbox(account)

    def has_access(self, account: str) -> bool:
        """Local mode: the account is in the access file with at least one entry. Remote mode: always."""
        return self._access.has_access(account)

    # --- signing in --------------------------------------------------------------------------------------

    async def sign_in(self, address: str, password: str, remote: str) -> tuple[LoginOutcome, str | None]:
        """Only accounts in the access file reach Dovecot, so the sign-in page cannot be used to test the passwords
        of the other mailboxes. Every other account gets the answer, the delay and the failure count of a wrong
        password, so the page does not tell which accounts have access either."""
        server = self._local_server()
        account = self.normalise(address)
        if account is None:
            return LoginOutcome.FOREIGN, None
        if self.limit_reached(account, remote):
            return LoginOutcome.LIMITED, account
        if not self.has_access(account):
            return await self._refused_unasked(account, remote, "no access"), account
        if not printable(password):
            return await self._refused_unasked(account, remote, "control characters"), account
        try:
            accepted = await anyio.to_thread.run_sync(server.verify_password, account, password)
        except MailServerUnavailable as error:
            log.error("sign-in check failed: %s", error)
            return LoginOutcome.UNAVAILABLE, account
        if not accepted:
            return self.refused(account, remote, "wrong password"), account
        self.cleared(account)
        return LoginOutcome.OK, account

    def _local_server(self) -> MailServer:
        if self._server is None:
            raise RuntimeError("signing in with Dovecot's password check is local mode's")
        return self._server

    async def _refused_unasked(self, account: str, remote: str, reason: str) -> LoginOutcome:
        await anyio.sleep(FAILURE_DELAY)
        return self.refused(account, remote, reason)

    def refused(self, account: str | None, remote: str, reason: str, *, domain: str | None = None) -> LoginOutcome:
        """Counts a failed sign-in against the account, the browser's address and (remote mode) the mail domain."""
        now = time.time()
        scopes = [f"address:{remote}"]
        if account:
            scopes.append(f"account:{account}")
        if domain:
            scopes.append(f"domain:{domain}")
        with self._store.transaction() as db:
            db.executemany("insert into login_failures (scope, at) values (?, ?)", [(scope, now) for scope in scopes])
        log.warning("sign-in refused (%s): %s from %s", reason, account or "-", remote)
        return LoginOutcome.WRONG

    def cleared(self, account: str) -> None:
        self._store.execute("delete from login_failures where scope = ?", (f"account:{account}",))

    def limit_reached(self, account: str, remote: str, domain: str | None = None) -> Limit | None:
        since = time.time() - FAILURE_WINDOW
        self._store.execute("delete from login_failures where at < ?", (since,))
        row = self._store.one(
            "select sum(scope = ?) as account, sum(scope = ?) as address, sum(scope = ?) as domain"
            " from login_failures where at >= ?",
            (f"account:{account}", f"address:{remote}", f"domain:{domain}", since),
        )
        assert row is not None
        if (row["account"] or 0) >= ACCOUNT_FAILURES:
            return "account"
        if (row["address"] or 0) >= ADDRESS_FAILURES:
            return "address"
        if domain and (row["domain"] or 0) >= DOMAIN_FAILURES:
            return "domain"
        return None

    # --- grants ------------------------------------------------------------------------------------------

    def create_grant(
        self,
        account: str,
        client_id: str,
        password: str,
        *,
        approved: bool,
        approved_by: str = "not required",
        remote: str | None = None,
        user_agent: str | None = None,
        mailbox_id: int | None = None,
        time_zone: str | None = None,
    ) -> Grant:
        """`time_zone`: the IANA name the sign-in page sent; anything else falls back to the service's zone."""
        now = time.time()
        zone = parse_zone(time_zone)
        grant = Grant(str(uuid.uuid4()), account, client_id, now, None, approved, mailbox_id, zone or self.default_zone)
        self._store.execute(
            "insert into grants (id, account, client_id, password, created_at, approved_at, approved_by, remote,"
            " user_agent, mailbox_id, time_zone) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                grant.id,
                account,
                client_id,
                self._box.encrypt(password),
                now,
                now if approved else None,
                approved_by if approved else None,
                remote,
                (user_agent or "")[:300] or None,
                mailbox_id,
                zone.key if zone else None,
            ),
        )
        log.info(
            "grant %s created for %s (client %s, %s)",
            grant.id,
            account,
            client_id,
            "approved" if approved else "waiting for approval",
        )
        return grant

    def approve(self, grant_id: str, by: str) -> bool:
        """True when this call approved a live connection that was waiting."""
        approved = self._store.execute(
            "update grants set approved_at = ?, approved_by = ? where id = ? and approved_at is null"
            " and revoked_at is null",
            (time.time(), by, grant_id),
        )
        if approved.rowcount == 1:
            log.info("grant %s approved by %s", grant_id, by)
        return approved.rowcount == 1

    def connection(self, grant_id: str) -> Connection | None:
        row = self._store.one(
            "select g.*, coalesce(json_extract(c.info, '$.client_name'), g.client_id) as client"
            " from grants g left join oauth_clients c using (client_id) where g.id = ?",
            (grant_id,),
        )
        if row is None:
            return None
        grant = Grant(
            row["id"],
            row["account"],
            row["client_id"],
            row["created_at"],
            row["last_used_at"],
            bool(row["approved_at"]),
            zone=self._zone(row["time_zone"]),
        )
        return Connection(grant, str(row["client"]), row["remote"], row["user_agent"], row["revoked_at"] is not None)

    def grant(self, grant_id: str) -> Grant | None:
        """A grant that still works: not revoked and its account still in the access file."""
        row = self._store.one("select * from grants where id = ? and revoked_at is null", (grant_id,))
        if row is None:
            return None
        if not self.has_access(row["account"]):
            if self._rules_loaded():
                self.revoke(row["id"], REMOVED)
            return None
        if row["approved_by"] == OWN_MAILBOX and not self.only_own_mailbox(row["account"]):
            self.revoke(row["id"], WIDENED)
            return None
        return Grant(
            row["id"],
            row["account"],
            row["client_id"],
            row["created_at"],
            row["last_used_at"],
            bool(row["approved_at"]),
            row["mailbox_id"],
            self._zone(row["time_zone"]),
        )

    def _zone(self, name: str | None) -> ZoneInfo:
        return parse_zone(name) or self.default_zone

    def revoke_removed(self) -> int:
        """Ends the connections of accounts no longer in the access file, for good: putting the account back later
        does not revive them. Nothing happens while no valid rules were ever loaded."""
        if not self._rules_loaded():
            return 0
        rows = self._store.all("select id, account, approved_by from grants where revoked_at is null")
        removed = [row["id"] for row in rows if not self.has_access(row["account"])]
        for grant_id in removed:
            self.revoke(grant_id, REMOVED)
        # A connection that needed no approval because the account opened only its own mailbox ends when the account
        # gets more: the next connection asks the administrator.
        widened = [
            row["id"]
            for row in rows
            if row["id"] not in removed
            and row["approved_by"] == OWN_MAILBOX
            and not self.only_own_mailbox(row["account"])
        ]
        for grant_id in widened:
            self.revoke(grant_id, WIDENED)
        return len(removed) + len(widened)

    def _rules_loaded(self) -> bool:
        return self._access.loaded

    def password(self, grant: Grant) -> str:
        row = self._store.one("select password from grants where id = ?", (grant.id,))
        assert row is not None
        if row["password"] == WIPED:
            # Only a call already under way when its connection was closed gets here.
            raise MailError(
                f"This connection of {grant.account} was closed; connect the connector again in the AI app."
            )
        return self._box.decrypt(row["password"])

    async def recheck(self, grant: Grant) -> None:
        """Asks Dovecot whether the password this grant signed in with still opens the mailbox."""
        server = self._local_server()
        try:
            accepted = await anyio.to_thread.run_sync(server.verify_password, grant.account, self.password(grant))
        except MailServerUnavailable:
            raise
        if not accepted:
            self.revoke(grant.id, "password changed")
            raise GrantEnded(
                f"The password of {grant.account} was changed, so this connection was closed. The person connects "
                "the connector again in the AI app (Claude: Settings → Connectors; ChatGPT: Plugins) and signs in "
                "with the new password."
            )
        self.touch(grant)

    def touch(self, grant: Grant) -> None:
        self._store.execute("update grants set last_used_at = ? where id = ?", (time.time(), grant.id))

    def revoke(self, grant_id: str, reason: str) -> None:
        now = time.time()
        with self._store.transaction() as db:
            db.execute(
                "update grants set revoked_at = ?, revoked_reason = ? where id = ? and revoked_at is null",
                (now, reason, grant_id),
            )
            db.execute(
                "update oauth_tokens set revoked_at = ? where grant_id = ? and revoked_at is null", (now, grant_id)
            )
        log.info("grant %s revoked: %s", grant_id, reason)

    def revoke_account(self, account: str, reason: str) -> int:
        rows = self._store.all("select id from grants where account = ? and revoked_at is null", (account,))
        for row in rows:
            self.revoke(row["id"], reason)
        return len(rows)

    def live_grants(self, account: str | None = None) -> list[dict[str, object]]:
        rows = self._store.all(
            "select g.id, g.account, g.created_at, g.last_used_at,"
            " coalesce(json_extract(c.info, '$.client_name'), g.client_id) as client"
            " from grants g left join oauth_clients c using (client_id)"
            " where g.revoked_at is null and (? is null or g.account = ?) order by g.created_at desc",
            (account, account),
        )
        return [dict(row) for row in rows if self.has_access(row["account"])]
