"""Remote mode: one person's own mailbox at any IMAP/SMTP provider, opened with their own login.

The person signs in with an address and its password, like adding an account in Thunderbird. The connector finds the
servers (imap_mail_mcp.discovery) or takes the ones typed in and checks the password with an IMAP and an SMTP login.
The servers and the login name go to `remote_mailboxes`; the password stays with the connection (the grant,
encrypted), so Claude and ChatGPT can each use their own app password. No copy of the mail it reads is kept;
a message waiting to be sent is held until it is sent or its preview expires.

A stored mailbox is the address together with its IMAP server and login name, so somebody who signs in under the same
address against another server (their own) does not touch the real mailbox's connections. A login the provider
refuses for good closes only the connection whose password it was; the person signs in again there. A connection whose
tokens have all expired or been revoked is closed and its password wiped; servers no connection uses are deleted.

Providers limit logins, and the service is one address on the internet for many people, so logged-in connections
are kept for a short while and reused, each only by the connection whose password opened it.
"""

import imaplib
import logging
import re
import smtplib
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

import anyio
import anyio.to_thread
from imapclient.exceptions import IMAPClientError

from imap_mail_mcp.accounts import CALLER, WIPED, Accounts, Grant, domain_of, printable
from imap_mail_mcp.compose import SmtpLogin
from imap_mail_mcp.config import Endpoint
from imap_mail_mcp.discovery import UNSUPPORTED, Discovered, Discovery, Provider, provider_of
from imap_mail_mcp.mail import COMMAND_TIMEOUT, MailError, MailServerUnavailable, MailSession, close_quietly
from imap_mail_mcp.net import REMOTE_PORTS, EndpointError, Kind, MailboxLogin, RemoteConnector, remote_endpoint
from imap_mail_mcp.store import Store

log = logging.getLogger(__name__)

PASSWORD_CHANGED = "password changed"
EXPIRED = "expired"
RECONNECT = (
    "The mail server no longer accepts the password of {account}, so this connection was closed. The person connects "
    "the connector again in the AI app (Claude: Settings → Connectors; ChatGPT: Plugins) and signs in with the "
    "mailbox's current password (or a new app password)."
)
# Login refusals that say nothing about the password (RFC 5530); every other refusal means it no longer works.
TEMPORARY_CODES = frozenset({"UNAVAILABLE", "LIMIT", "INUSE", "SERVERBUG"})
_CODE = re.compile(r"\[([A-Z][A-Z0-9-]*)")

LOGIN_TIMEOUT = 20.0
NOOP_TIMEOUT = 10.0
PER_MAILBOX_SESSIONS = 2
WAIT_FOR_SESSION = 30.0
IDLE_KEPT = 2
IDLE_SECONDS = 60.0
# A connection is not reused longer than this, so a password changed at the provider ends the grants within minutes
# even under steady use.
MAX_AGE = 600.0
# The servers of a mailbox no connection uses any more are deleted after this.
UNUSED_SECONDS = 3600.0
# A new connection gets its tokens within minutes of signing in (the authorization code lives 5 minutes).
ABANDONED_GRACE = 900.0
SIGN_IN_THREADS = 8


class LoginRefused(MailError):
    """The server refused the password (not a temporary refusal)."""

    def __init__(self, code: str, text: str):
        super().__init__(text)
        self.code = code


def response_code(text: str) -> str:
    match = _CODE.search(text)
    return match.group(1) if match else ""


@dataclass(frozen=True)
class StoredMailbox:
    id: int
    login: MailboxLogin


class RemoteMailboxes:
    def __init__(self, store: Store, accounts: Accounts):
        self._store = store
        self._accounts = accounts

    def get(self, mailbox_id: int) -> StoredMailbox | None:
        row = self._store.one("select * from remote_mailboxes where id = ?", (mailbox_id,))
        if row is None:
            return None
        login = MailboxLogin(
            row["account"],
            row["username"],
            Endpoint(row["imap_host"], row["imap_port"], row["imap_security"]),
            Endpoint(row["smtp_host"], row["smtp_port"], row["smtp_security"]),
        )
        return StoredMailbox(row["id"], login)

    def save(self, login: MailboxLogin) -> int:
        """Stores (or refreshes) the servers of a mailbox whose login just worked."""
        key = (login.address, login.imap.host, login.username)
        values = (login.imap.port, login.imap.security, login.smtp.host, login.smtp.port, login.smtp.security)
        row = self._store.one(
            "insert into remote_mailboxes (account, imap_host, username, imap_port, imap_security, smtp_host,"
            " smtp_port, smtp_security, updated_at) values (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " on conflict (account, imap_host, username) do update set imap_port = excluded.imap_port,"
            " imap_security = excluded.imap_security, smtp_host = excluded.smtp_host, smtp_port = excluded.smtp_port,"
            " smtp_security = excluded.smtp_security, updated_at = excluded.updated_at returning id",
            (*key, *values, time.time()),
        )
        assert row is not None
        return int(row["id"])

    def smtp_login(self, grant: Grant) -> SmtpLogin:
        stored = self.get(grant.mailbox_id) if grant.mailbox_id is not None else None
        if stored is None or stored.login.address != grant.account:
            raise MailError(RECONNECT.format(account=grant.account))
        return SmtpLogin(stored.login.smtp, stored.login.username)

    def close_abandoned(self, grace: float = ABANDONED_GRACE) -> int:
        """Closes connections whose access and refresh tokens have all expired or been revoked (the person removed
        the connector, or it was unused for the refresh token's lifetime), then wipes the password of every closed
        remote connection. Returns how many were closed now."""
        now = time.time()
        abandoned = self._store.all(
            "select id from grants where mailbox_id is not null and revoked_at is null and created_at < ?"
            " and not exists (select 1 from oauth_tokens t where t.grant_id = grants.id and t.revoked_at is null"
            " and t.expires_at > ?)",
            (now - grace, now),
        )
        for row in abandoned:
            self._accounts.revoke(row["id"], EXPIRED)
        self._store.execute(
            "update grants set password = ? where mailbox_id is not null and revoked_at is not null and password != ?",
            (WIPED, WIPED),
        )
        return len(abandoned)

    def forget_unused(self, older_than: float = UNUSED_SECONDS) -> int:
        """Deletes the servers of mailboxes that no live connection uses. Closed connections keep their history in
        `grants`, without the link to the deleted mailbox."""
        unused = (
            "select id from remote_mailboxes where updated_at < ? and not exists"
            " (select 1 from grants where grants.mailbox_id = remote_mailboxes.id and grants.revoked_at is null)"
        )
        with self._store.transaction() as db:
            cutoff = (time.time() - older_than,)
            db.execute(f"update grants set mailbox_id = null where mailbox_id in ({unused})", cutoff)
            return db.execute(f"delete from remote_mailboxes where id in ({unused})", cutoff).rowcount


@dataclass
class _Pooled:
    client: Any
    born: float
    since: float


class RemoteMailServer:
    """Sessions to the caller's own remote mailbox, with its own login, through a small pool of connections."""

    def __init__(
        self,
        mailboxes: RemoteMailboxes,
        accounts: Accounts,
        connector: RemoteConnector,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._mailboxes = mailboxes
        self._accounts = accounts
        self._connector = connector
        self._clock = clock
        self._lock = threading.Lock()
        # Keyed by grant: a connection logged in with one grant's password never serves another grant.
        self._idle: dict[str, list[_Pooled]] = {}
        # Keyed by stored mailbox: what the provider sees is connections to one account.
        self._limits: dict[int, threading.BoundedSemaphore] = {}

    def login(self, login: MailboxLogin, password: str) -> Any:
        """A logged-in IMAPClient. Raises LoginRefused when the password does not work, MailServerUnavailable when
        the server cannot be asked now, EndpointError for a server the connector does not connect to."""
        client = self._connector.imap(login.imap, LOGIN_TIMEOUT)
        try:
            # imaplib's own login keeps a dropped connection (abort) apart from a refusal; imapclient's wraps both.
            client._imap.login(login.username, password)
        except imaplib.IMAP4.abort as error:
            close_quietly(client)
            raise MailServerUnavailable(
                f"the connection to {login.imap.host} broke during sign-in ({error})"
            ) from error
        except imaplib.IMAP4.error as error:
            close_quietly(client)
            text = _text(error)
            code = response_code(text)
            if code in TEMPORARY_CODES:
                raise MailServerUnavailable(
                    f"the mail server {login.imap.host} turned the sign-in away for now ({text}); try again in a few "
                    "minutes"
                ) from error
            raise LoginRefused(code, text) from error
        except UnicodeError as error:
            close_quietly(client)
            raise LoginRefused("", "the password has characters the server does not accept") from error
        except OSError as error:
            close_quietly(client)
            raise MailServerUnavailable(
                f"the connection to {login.imap.host} broke during sign-in ({error})"
            ) from error
        client.normalise_times = False
        return client

    def adopt(self, grant_id: str, client: Any) -> None:
        """Keeps the connection a sign-in just logged in, for the new grant's calls that follow."""
        now = self._clock()
        self._give_back(grant_id, _Pooled(client, now, now))

    @contextmanager
    def session(self, mailbox: str, timeout: float = COMMAND_TIMEOUT) -> Iterator[MailSession]:
        grant = CALLER.get()
        if grant is None or grant.mailbox_id is None:
            raise MailError("This connection is no longer valid; connect the connector again in the AI app.")
        if mailbox != grant.account:
            raise MailError(f"{grant.account} has no access to {mailbox}; this connection opens only its own mailbox")
        stored = self._mailboxes.get(grant.mailbox_id)
        if stored is None or stored.login.address != grant.account:
            raise MailError(RECONNECT.format(account=grant.account))
        limit = self._limit(stored.id)
        if not limit.acquire(timeout=WAIT_FOR_SESSION):
            raise MailServerUnavailable("too many requests to this mailbox at once; try again in a moment")
        try:
            pooled = self._take(grant.id) or self._open(stored, grant)
            pooled.client.socket().settimeout(timeout)
            try:
                yield MailSession(pooled.client, mailbox)
            except TimeoutError as error:
                close_quietly(pooled.client)
                raise MailError("the mail server took too long; narrow the search (dates, folder, sender)") from error
            except (imaplib.IMAP4.abort, OSError, MailServerUnavailable) as error:
                close_quietly(pooled.client)
                if isinstance(error, MailServerUnavailable):
                    raise
                raise MailServerUnavailable(f"the connection to the mail server broke: {error}") from error
            except (MailError, IMAPClientError):
                # A refused command leaves the connection usable.
                self._give_back(grant.id, pooled)
                raise
            except BaseException:
                close_quietly(pooled.client)
                raise
            else:
                self._give_back(grant.id, pooled)
        finally:
            limit.release()

    def _open(self, stored: StoredMailbox, grant: Grant) -> _Pooled:
        try:
            client = self.login(stored.login, self._accounts.password(grant))
        except LoginRefused as refused:
            self._accounts.revoke(grant.id, PASSWORD_CHANGED)
            self.forget(grant.id)
            log.warning(
                "%s: the server refused the password of connection %s (%s); it was closed",
                stored.login.address,
                grant.id,
                refused.code or "no code",
            )
            raise MailError(RECONNECT.format(account=stored.login.address)) from refused
        now = self._clock()
        return _Pooled(client, now, now)

    def _take(self, grant_id: str) -> _Pooled | None:
        while True:
            with self._lock:
                idle = self._idle.get(grant_id)
                if not idle:
                    return None
                pooled = idle.pop()
            if self._clock() - pooled.born > MAX_AGE:
                close_quietly(pooled.client)
                continue
            try:
                pooled.client.socket().settimeout(NOOP_TIMEOUT)
                pooled.client.noop()
            except Exception:  # noqa: BLE001 - a dead connection: open another
                close_quietly(pooled.client)
                continue
            return pooled

    def _give_back(self, grant_id: str, pooled: _Pooled) -> None:
        pooled.since = self._clock()
        with self._lock:
            idle = self._idle.setdefault(grant_id, [])
            if len(idle) < IDLE_KEPT:
                idle.append(pooled)
                return
        close_quietly(pooled.client)

    def _limit(self, mailbox_id: int) -> threading.BoundedSemaphore:
        with self._lock:
            return self._limits.setdefault(mailbox_id, threading.BoundedSemaphore(PER_MAILBOX_SESSIONS))

    def close_idle(self, max_idle: float = IDLE_SECONDS) -> int:
        """Logs out connections idle for `max_idle` seconds or older than MAX_AGE. Blocking."""
        now = self._clock()
        expired: list[_Pooled] = []
        with self._lock:
            for grant_id, idle in list(self._idle.items()):
                keep = [item for item in idle if now - item.since < max_idle and now - item.born <= MAX_AGE]
                expired += [item for item in idle if item not in keep]
                if keep:
                    self._idle[grant_id] = keep
                else:
                    del self._idle[grant_id]
        for item in expired:
            close_quietly(item.client)
        return len(expired)

    def forget(self, grant_id: str) -> None:
        """Logs out the grant's pooled connections."""
        with self._lock:
            idle = self._idle.pop(grant_id, [])
        for item in idle:
            close_quietly(item.client)

    def close_all(self) -> None:
        with self._lock:
            idle = [item for items in self._idle.values() for item in items]
            self._idle.clear()
        for item in idle:
            close_quietly(item.client)


def _text(error: BaseException) -> str:
    value = error.args[0] if error.args else error
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


# --- signing in ------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ServerFields:
    """The "Server settings" section of the sign-in page, as shown or as sent back."""

    imap_host: str = ""
    imap_port: int = 993
    smtp_host: str = ""
    smtp_port: int = 465
    username: str = ""
    # The mail domain the fields were filled in for; empty when the person typed them in.
    domain: str = ""

    @classmethod
    def of(cls, login: MailboxLogin) -> "ServerFields":
        username = "" if login.username == login.address else login.username
        return cls(
            login.imap.host, login.imap.port, login.smtp.host, login.smtp.port, username, domain_of(login.address)
        )


SignInStatus = Literal["ok", "invalid", "limited", "unsupported", "settings", "wrong", "access_off", "unavailable"]


@dataclass(frozen=True)
class SignInResult:
    status: SignInStatus
    account: str | None = None
    error: str = ""
    # Prefill for the server settings section; `open` shows it unfolded.
    fields: ServerFields | None = None
    open: bool = False
    provider: Provider | None = None
    mailbox_id: int | None = None
    # The IMAP connection the check logged in; RemoteSignIn.keep hands it to the new grant.
    client: Any = None


def outside(domains: frozenset[str]) -> str:
    """Said before anything is asked of any server: the address is not one this service opens."""
    shown = sorted(domains)
    listed = ", ".join(shown[:5]) + (f" and {len(shown) - 5} more" if len(shown) > 5 else "")
    return f"This service opens only mailboxes at {listed}. Use an address there."


APP_PASSWORDS: dict[Provider, tuple[str, str]] = {
    "google": (
        "Gmail and Google Workspace accept only an app password here.",
        "https://myaccount.google.com/apppasswords",
    ),
    "icloud": ("iCloud accepts only an app password here.", "https://support.apple.com/en-us/102654"),
    "yahoo": ("Yahoo accepts only an app password here.", "https://help.yahoo.com/kb/SLN15241.html"),
    "fastmail": (
        "Fastmail accepts only an app password here.",
        "https://www.fastmail.help/hc/en-us/articles/360058752854-App-passwords",
    ),
}
# What the sign-in page says for each provider in UNSUPPORTED: its title and the text.
NOT_SUPPORTED: dict[Provider, tuple[str, str]] = {
    "microsoft": (
        "Microsoft mailboxes",
        "Signing in to Microsoft mailboxes (Outlook.com, Hotmail, Live, Microsoft 365) is not supported. "
        "Use an address at another mail provider.",
    ),
    "proton": (
        "Proton Mail",
        "Proton Mail opens to other mail apps only through the Proton Mail Bridge app on your own computer, so it "
        "is not supported here. Use an address at another mail provider.",
    ),
}


def _unsupported(account: str, provider: Provider) -> SignInResult:
    return SignInResult("unsupported", account, NOT_SUPPORTED[provider][1], provider=provider)


# A refusal that says the protocol is switched off for the mailbox, not that the password is wrong: free and hosted
# providers often keep IMAP or SMTP off until it is turned on in webmail.
_ACCESS_OFF = re.compile(
    r"\b(?:(?P<a>imap|smtp|pop3?)\W+(?:access\W+)?(?:is\W+)?(?:disabled|turned\W+off|not\W+enabled)"
    r"|(?:enable|activate|turn\W+on)\W+(?:\w+\W+){0,2}?(?P<b>imap|smtp)"
    r"|not\W+enabled\W+for\W+(?P<c>imap|smtp))\b",
    re.IGNORECASE,
)
# Providers send one text for both a wrong password and access turned off, so the hint names both.
ACCESS_OFF = (
    "Your provider refused the sign-in: either the password is wrong or {kind} access is turned off for this mailbox. "
    "Check the password, and turn {kind} access on in the mailbox's webmail or account settings, then try again."
)


def access_off(text: str) -> str | None:
    """The hint for a refusal saying IMAP or SMTP is turned off for the mailbox; None for any other refusal."""
    match = _ACCESS_OFF.search(text)
    if match is None:
        return None
    kind = (match.group("a") or match.group("b") or match.group("c")).upper()
    return ACCESS_OFF.format(kind="IMAP" if kind.startswith("POP") else kind)


def _port(value: str, kind: Kind) -> int:
    try:
        port = int(value)
    except ValueError:
        port = 0
    return port if port in REMOTE_PORTS[kind] else next(iter(REMOTE_PORTS[kind]))


def fields_from_form(form: dict[str, str]) -> ServerFields | None:
    """The settings the person sent, or None when the section was left empty."""
    imap_host, smtp_host = form.get("imap_host", "").strip(), form.get("smtp_host", "").strip()
    if not imap_host and not smtp_host:
        return None
    return ServerFields(
        imap_host[:253],
        _port(form.get("imap_port", ""), "imap"),
        smtp_host[:253],
        _port(form.get("smtp_port", ""), "smtp"),
        form.get("username", "").strip()[:320],
        form.get("settings_for", "").strip().lower()[:253],
    )


def _guess(domain: str, found: Discovered | None) -> ServerFields:
    imap = found.imap if found and found.imap else Endpoint(f"imap.{domain}", 993, "ssl")
    smtp = found.smtp if found and found.smtp else Endpoint(f"smtp.{domain}", 465, "ssl")
    return ServerFields(imap.host, imap.port, smtp.host, smtp.port, "", domain)


class RemoteSignIn:
    def __init__(
        self,
        accounts: Accounts,
        mailboxes: RemoteMailboxes,
        server: RemoteMailServer,
        connector: RemoteConnector,
        discovery: Discovery,
        domains: frozenset[str] = frozenset(),
    ):
        """`domains` (MAILMCP_REMOTE_DOMAINS): the mail domains people may sign in with; empty: any."""
        self._domains = domains
        self._accounts = accounts
        self._mailboxes = mailboxes
        self._server = server
        self._connector = connector
        self._discovery = discovery
        self._threads = anyio.CapacityLimiter(SIGN_IN_THREADS)

    async def sign_in(self, email: str, password: str, fields: ServerFields | None, remote: str) -> SignInResult:
        account = self._accounts.normalise(email)
        if account is None:
            return SignInResult("invalid", error="Enter a full e-mail address, e.g. jane@example.com.")
        domain = domain_of(account)
        if self._domains and domain not in self._domains:
            return SignInResult("invalid", account, outside(self._domains))
        limited = self._accounts.limit_reached(account, remote, domain)
        if limited == "domain":
            return SignInResult(
                "limited", account, f"Too many failed sign-ins to mailboxes at {domain}. Try again in 15 minutes."
            )
        if limited:
            return SignInResult("limited", account, "Too many failed attempts. Try again in 15 minutes.")
        if (known := provider_of(domain)) in UNSUPPORTED:
            return _unsupported(account, known)
        if not printable(password):
            self._accounts.refused(account, remote, "control characters")
            return SignInResult("wrong", account, "Wrong e-mail or password.")
        if fields is not None and fields.domain and fields.domain != domain:
            fields = None  # filled in for another address
        if fields is None:
            found = await self._discovery.discover(account)
            mx = found.mx
            known = found.provider if found.provider in UNSUPPORTED else provider_of(domain, mx)
            if known in UNSUPPORTED:
                return _unsupported(account, known)
            if found.settings is None:
                return SignInResult(
                    "settings",
                    account,
                    f"We could not find the mail servers for {domain}. Enter them below: they are in your provider's "
                    "mail settings (IMAP and SMTP).",
                    _guess(domain, found),
                    open=True,
                )
            login = found.settings.login(account)
        else:
            try:
                login = MailboxLogin(
                    account,
                    fields.username or account,
                    remote_endpoint("imap", fields.imap_host, fields.imap_port),
                    remote_endpoint("smtp", fields.smtp_host, fields.smtp_port),
                )
            except EndpointError as error:
                return SignInResult("settings", account, _endpoint_error(error), fields, open=True)
            mx = await self._discovery.mx(domain)
            if (known := provider_of(domain, (*mx, login.imap.host, login.smtp.host))) in UNSUPPORTED:
                return _unsupported(account, known)
        provider = provider_of(domain, (*mx, login.imap.host, login.smtp.host))
        shown = ServerFields.of(login)
        return await self._check(account, password, login, shown, provider, remote)

    async def _check(
        self,
        account: str,
        password: str,
        login: MailboxLogin,
        shown: ServerFields,
        provider: Provider | None,
        remote: str,
    ) -> SignInResult:
        domain = domain_of(account)
        try:
            client = await anyio.to_thread.run_sync(self._server.login, login, password, limiter=self._threads)
        except LoginRefused as refusal:
            self._accounts.refused(account, remote, "wrong password", domain=domain)
            off = access_off(str(refusal))
            if off:
                return SignInResult("access_off", account, off, shown, False, provider)
            return SignInResult(
                "wrong", account, f"The mail server did not accept the password for {account}.", shown, False, provider
            )
        except EndpointError as error:
            self._accounts.refused(None, remote, "server refused")
            return SignInResult("settings", account, _endpoint_error(error), shown, open=True)
        except MailServerUnavailable as error:
            log.info("sign-in for %s: %s", account, error)
            self._accounts.refused(None, remote, "server unreachable")
            return SignInResult(
                "unavailable",
                account,
                f"The server {login.imap.host} does not answer. Check the server settings or try again in a moment.",
                shown,
                open=True,
            )
        try:
            smtp_refused = await anyio.to_thread.run_sync(self._check_smtp, login, password, limiter=self._threads)
        except EndpointError as error:
            await anyio.to_thread.run_sync(close_quietly, client, limiter=self._threads)
            self._accounts.refused(None, remote, "server refused")
            return SignInResult("settings", account, _endpoint_error(error), shown, open=True)
        except MailError as error:
            await anyio.to_thread.run_sync(close_quietly, client, limiter=self._threads)
            log.info("sign-in for %s: SMTP %s", account, error)
            self._accounts.refused(None, remote, "smtp unreachable")
            return SignInResult(
                "unavailable",
                account,
                f"The sending server {login.smtp.host} does not answer. Check the SMTP settings or try again in a moment.",
                shown,
                open=True,
            )
        if smtp_refused is not None:
            await anyio.to_thread.run_sync(close_quietly, client, limiter=self._threads)
            self._accounts.refused(account, remote, "smtp refused", domain=domain)
            off = access_off(smtp_refused)
            if off:
                return SignInResult("access_off", account, off, shown, False, provider)
            return SignInResult(
                "settings",
                account,
                f"The sending server {login.smtp.host} did not accept the sign-in. Check the SMTP settings and the user name.",
                shown,
                open=True,
            )
        mailbox_id = self._mailboxes.save(login)
        self._accounts.cleared(account)
        return SignInResult("ok", account, mailbox_id=mailbox_id, provider=provider, client=client)

    def keep(self, grant_id: str, client: Any) -> None:
        """The sign-in's logged-in connection serves the grant it created."""
        self._server.adopt(grant_id, client)

    def _check_smtp(self, login: MailboxLogin, password: str) -> str | None:
        """The SMTP server's refusal of the login, or None when it accepts it. Raises MailError when it cannot be
        asked."""
        client = self._connector.smtp(login.smtp, LOGIN_TIMEOUT)
        try:
            client.login(login.username, password)
        except smtplib.SMTPAuthenticationError as error:
            reply = error.smtp_error
            return reply.decode("utf-8", "replace") if isinstance(reply, bytes) else str(reply)
        except smtplib.SMTPNotSupportedError as error:
            raise MailError("the SMTP server offers no sign-in") from error
        except (OSError, smtplib.SMTPException, ssl.SSLError) as error:
            raise MailServerUnavailable(str(error)) from error
        finally:
            try:
                client.quit()
            except (OSError, smtplib.SMTPException):
                client.close()
        return None


def _endpoint_error(error: EndpointError) -> str:
    text = str(error)
    if "non-public" in text:
        host = text.split(" ", 1)[0]
        return f"The server {host} cannot be reached from the internet. Check the server name."
    kind = "IMAP" if text.startswith("IMAP") else "SMTP"
    ports = "993 (SSL) or 143 (STARTTLS)" if kind == "IMAP" else "465 (SSL) or 587 (STARTTLS)"
    return f"{kind} server: enter the server name (e.g. {kind.lower()}.example.com) and port {ports}."
