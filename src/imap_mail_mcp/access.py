"""Who may use which mailboxes: a TOML file on the server, read again whenever it changes.

    domain = "example.com"

    [access]
    "zoe.adams" = ["zoe.adams"]           # the account and its own mailbox

The community edition (this module) opens every listed account's own mailbox and nothing more. Other mailboxes,
groups and "*" are the team edition's (imap_mail_mcp.ee.access), which needs a license key:

    [groups]
    support = ["support", "shop", "office"]

    [access]
    "zoe.adams" = ["*"]                   # every mailbox, also ones created later
    "support" = ["@support", "invoicing"] # a group and one more mailbox

On a server with several mail domains (MAILMCP_DOMAIN=*) the file has no `domain` and names full addresses. A line
lets every mailbox on the server sign in and open its own mailbox, without listing them (community edition):

    everyone_own_mailbox = true

A file with an error is refused and the last valid version keeps working; `imap-mail-mcp check` shows the error.
A valid version is also copied to the state directory, so a restart with a broken file still has rules to apply.
"""

import logging
import os
import re
import threading
import time
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from imap_mail_mcp.directory import MailboxDirectory

log = logging.getLogger(__name__)

ALL = "*"
_LOCAL = re.compile(r"^[a-z0-9][a-z0-9._%+'&-]*$")


class AccessFileError(Exception):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass(frozen=True)
class Policy:
    # The domain of bare names; None when the connector serves every mail domain of the server.
    domain: str | None
    # account address -> mailbox addresses, or ALL; groups already expanded
    accounts: dict[str, frozenset[str]] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    # Every mailbox the server has that [access] does not list opens its own mailbox.
    everyone_own: bool = False

    def entries(self, account: str, existing: frozenset[str] | None = None) -> frozenset[str]:
        """What the account opens. A listed account gets its list (an empty one shuts it out, also with
        everyone_own); with everyone_own, any other mailbox of the server gets itself."""
        account = account.lower()
        listed = self.accounts.get(account)
        if listed is not None:
            return listed
        if self.everyone_own and self._on_server(account, existing):
            return frozenset({account})
        return frozenset()

    def _on_server(self, address: str, existing: frozenset[str] | None) -> bool:
        # Without the server's list, any address in the domain: Dovecot still checks the password, and an unreadable
        # list must not close every connection.
        if existing is not None:
            return address in existing
        return self.domain is None or address.endswith("@" + self.domain)

    def mailboxes(self, account: str, existing: frozenset[str] | None) -> list[str]:
        """The account's mailboxes that exist on the server, sorted; ALL means all of them. Without the server's
        list, the named ones."""
        entries = self.entries(account, existing)
        if existing is None:
            return sorted(entries - {ALL})
        return sorted(existing if ALL in entries else entries & existing)

    def allows(self, account: str, mailbox: str, existing: frozenset[str] | None) -> bool:
        entries = self.entries(account, existing)
        mailbox = mailbox.lower()
        if mailbox in entries:
            return True
        # "*" opens mailboxes the server knows; without the list, any address in the domain (none when the connector
        # serves every domain).
        if ALL in entries:
            if existing is not None:
                return mailbox in existing
            return self.domain is not None and mailbox.endswith("@" + self.domain)
        return False

    def has_account(self, account: str, existing: frozenset[str] | None = None) -> bool:
        return bool(self.entries(account, existing))


def _syntax_error(error: tomllib.TOMLDecodeError) -> str:
    place = re.search(r"\(at line (\d+), column (\d+)\)", str(error))
    where = f"at line {place[1]}, column {place[2]}" if place else "at the end of the file"
    return f"syntax error {where}: check the quotes around names, the commas in lists and the closing brackets [ ]"


# Reads the file's text into a policy: parse_own here, or the team edition's parser.
Parser = Callable[[str, str | None, frozenset[str] | None], Policy]
SECTIONS = {"domain", "everyone_own_mailbox", "groups", "access"}
_HOST = re.compile(r"^[a-z0-9.-]+\.[a-z]{2,}$")


def read_toml(text: str) -> dict[str, object]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise AccessFileError([_syntax_error(error)]) from error


def check_sections(data: dict[str, object], errors: list[str]) -> None:
    unknown = set(data) - SECTIONS
    if unknown:
        errors.append(
            f"unknown sections or keys: {', '.join(sorted(unknown))} "
            "(allowed: domain, everyone_own_mailbox, [groups], [access])"
        )


def file_domain(data: dict[str, object], default_domain: str | None, errors: list[str]) -> str | None:
    """The domain of bare names: the file's `domain`, else the service's; None means full addresses only."""
    domain = data.get("domain", default_domain)
    if domain is None:
        return None
    if not isinstance(domain, str) or not _HOST.match(domain.lower()):
        errors.append(f"domain: {domain!r} is not a domain")
        return default_domain.lower() if default_domain else None
    return domain.lower()


def everyone_own(data: dict[str, object], errors: list[str]) -> bool:
    value = data.get("everyone_own_mailbox", False)
    if not isinstance(value, bool):
        errors.append(f"everyone_own_mailbox: expected true or false, got {value!r}")
        return False
    return value


def access_table(data: dict[str, object], open_to_everyone: bool, errors: list[str]) -> dict[str, object]:
    """[access]; it may be left out when every mailbox opens its own."""
    raw = data.get("access")
    if raw is None and open_to_everyone:
        return {}
    if not isinstance(raw, dict):
        errors.append("no [access] table with accounts")
        return {}
    return raw


def mailbox_address(value: object, where: str, domain: str | None, errors: list[str]) -> str | None:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{where}: expected a mailbox name, got {value!r}")
        return None
    text = value.strip().lower()
    local, _, host = text.partition("@")
    if domain is None and not host:
        errors.append(f"{where}: {value!r} needs the full address (name@domain): the file has no domain")
        return None
    if host and domain is not None and host != domain:
        errors.append(f"{where}: {value!r} is outside the domain {domain}")
        return None
    if host and not _HOST.match(host):
        errors.append(f"{where}: {value!r} is not a valid address")
        return None
    if not _LOCAL.match(local):
        errors.append(f"{where}: {value!r} is not a valid mailbox name")
        return None
    return f"{local}@{host or domain}"


def account_warnings(accounts: dict[str, frozenset[str]], existing: frozenset[str] | None) -> list[str]:
    warnings: list[str] = []
    if existing is not None:
        for account in accounts:
            if account not in existing:
                warnings.append(f"account {account} does not exist on the server, so it cannot sign in")
    for account, values in accounts.items():
        if not values:
            warnings.append(f"account {account} has an empty mailbox list, so it has no access")
    return warnings


def _names_another(value: object, account: str, domain: str | None) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip().lower()
    if text == ALL or text.startswith("@"):
        return True
    return (text if "@" in text else f"{text}@{domain}") != account


def parse_own(text: str, default_domain: str | None, existing: frozenset[str] | None = None) -> Policy:
    """Every account in [access] with a non-empty list opens its own mailbox. Whatever else a list names stays
    closed, with a warning: a file written for the team edition keeps working, narrowed to own mailboxes."""
    errors: list[str] = []
    data = read_toml(text)
    check_sections(data, errors)
    domain = file_domain(data, default_domain, errors)
    open_to_everyone = everyone_own(data, errors)

    raw_access = access_table(data, open_to_everyone, errors)
    accounts: dict[str, frozenset[str]] = {}
    wider: list[str] = []
    if raw_access:
        for name, values in raw_access.items():
            account = mailbox_address(name, f"[access] {name}", domain, errors)
            if not isinstance(values, list):
                errors.append(f'[access] {name}: expected a list, e.g. ["{name}"]')
                continue
            if account is None:
                continue
            if account in accounts:
                errors.append(f"[access] {account} appears twice")
            accounts[account] = frozenset({account}) if values else frozenset()
            if any(_names_another(value, account, domain) for value in values):
                wider.append(account)

    if errors:
        raise AccessFileError(errors)

    warnings = account_warnings(accounts, existing)
    if data.get("groups"):
        warnings.append("[groups] works only in the team edition (with a license key)")
    for account in wider:
        warnings.append(
            f"account {account}: mailboxes other than its own need the team edition (a license key), "
            "so it opens only its own"
        )
    return Policy(domain=domain, accounts=accounts, warnings=tuple(warnings), everyone_own=open_to_everyone)


@dataclass(frozen=True)
class Status:
    loaded_from: str
    loaded_at: float
    error: str | None


class AccessFile:
    """The current policy; every call checks whether the file changed and reads it again if so."""

    def __init__(
        self,
        path: Path,
        default_domain: str | None,
        state_dir: Path,
        *,
        parser: Parser,
        valid_until: float | None = None,
    ):
        self._path = path
        self._domain = default_domain
        self._parser = parser
        # When the parser's answer changes without the file changing (a license that expires): read it again then.
        self._valid_until = valid_until
        self._last_good = state_dir / "access.last-good.toml"
        self._lock = threading.Lock()
        self._seen: tuple[int, int, int] | None = None
        self._policy = Policy(domain=default_domain)
        self._status = Status("none", 0.0, None)
        self._load_initial()

    @property
    def status(self) -> Status:
        return self._status

    def policy(self) -> Policy:
        with self._lock:
            self._refresh()
            return self._policy

    def _load_initial(self) -> None:
        with self._lock:
            self._refresh()
            if self._status.error is None:
                return
            # The file is broken or missing at start: fall back to the last version that was valid.
            try:
                self._policy = self._parser(self._last_good.read_text(encoding="utf-8"), self._domain, None)
                self._status = Status(str(self._last_good), time.time(), self._status.error)
                log.error("access file refused at start, using the last valid copy: %s", self._status.error)
            except (OSError, AccessFileError) as error:
                log.error("no valid access rules (%s); nobody has access until the file is fixed", error)

    def _past_valid_until(self) -> bool:
        if self._valid_until is None or time.time() < self._valid_until:
            return False
        self._valid_until = None
        return True

    def _refresh(self) -> None:
        try:
            stat = os.stat(self._path)
        except OSError as error:
            if self._seen != (0, 0, 0):
                self._seen = (0, 0, 0)
                self._status = Status(self._status.loaded_from, self._status.loaded_at, f"file unavailable: {error}")
                log.error("access file unavailable, keeping the previous rules: %s", error)
            return
        key = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        if key == self._seen and not self._past_valid_until():
            return
        self._seen = key
        try:
            text = self._path.read_text(encoding="utf-8")
            policy = self._parser(text, self._domain, None)
        except (OSError, UnicodeDecodeError, AccessFileError) as error:
            self._status = Status(self._status.loaded_from, self._status.loaded_at, str(error))
            log.error("access file refused, keeping the previous rules: %s", error)
            return
        self._policy = policy
        self._status = Status(str(self._path), time.time(), None)
        log.info("access rules loaded: %d accounts", len(policy.accounts))
        try:
            self._last_good.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._last_good.with_suffix(".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self._last_good)
        except OSError as error:
            log.warning("cannot keep a copy of the valid access file: %s", error)


class AccessRules(Protocol):
    """Which mailboxes an account opens. Local mode: the access file and the server's mailbox list; remote mode: each
    account its own mailbox only."""

    @property
    def loaded(self) -> bool:
        """Valid rules were read at least once; nothing is revoked for lack of access before that."""
        ...

    def mailboxes(self, account: str) -> list[str]: ...

    def allows(self, account: str, mailbox: str) -> bool: ...

    def only_own_mailbox(self, account: str) -> bool: ...

    def has_access(self, account: str) -> bool: ...


class FileAccess:
    def __init__(self, access: AccessFile, directory: MailboxDirectory):
        self._access = access
        self._directory = directory

    @property
    def loaded(self) -> bool:
        return self._access.status.loaded_at > 0

    def mailboxes(self, account: str) -> list[str]:
        return self._access.policy().mailboxes(account, self._directory.mailboxes())

    def allows(self, account: str, mailbox: str) -> bool:
        return self._access.policy().allows(account, mailbox, self._directory.mailboxes())

    def only_own_mailbox(self, account: str) -> bool:
        """The connector opens nothing more for this account than its own password opens in Thunderbird."""
        return self._access.policy().entries(account, self._directory.mailboxes()) == frozenset({account})

    def has_access(self, account: str) -> bool:
        """The account is in the access file with at least one entry (also "*" when the mailbox list is down), or
        every mailbox opens its own and this one is on the server."""
        return self._access.policy().has_account(account, self._directory.mailboxes())


class OwnMailboxOnly:
    """Remote mode: whoever signed in with a mailbox's own password opens that mailbox and nothing else."""

    loaded = True

    def mailboxes(self, account: str) -> list[str]:
        return [account]

    def allows(self, account: str, mailbox: str) -> bool:
        return mailbox.lower() == account

    def only_own_mailbox(self, account: str) -> bool:
        return True

    def has_access(self, account: str) -> bool:
        return True


def describe(policy: Policy, existing: frozenset[str] | None) -> Iterable[str]:
    """Lines for `check`: each account and what it opens."""
    for account in sorted(policy.accounts):
        entries = policy.entries(account)
        if ALL in entries:
            count = len(policy.mailboxes(account, existing))
            scope = f"all mailboxes ({count})" if existing is not None else "all mailboxes"
        else:
            scope = ", ".join(_short(mailbox, policy.domain) for mailbox in sorted(entries)) or "none"
        yield f"{account}: {scope}"
    if policy.everyone_own:
        others = None if existing is None else len(existing - set(policy.accounts))
        number = f" ({others})" if others is not None else ""
        yield f"every other mailbox on the server{number}: its own mailbox"


def _short(mailbox: str, domain: str | None) -> str:
    return mailbox.split("@")[0] if domain and mailbox.endswith("@" + domain) else mailbox
