"""Finding a mailbox's IMAP and SMTP servers from its address, in Thunderbird's order (remote mode).

1. the domain's own autoconfig file (autoconfig.<domain>, <domain>/.well-known/autoconfig);
2. Mozilla's ISPDB for the domain;
3. the domain's MX host, then ISPDB for the provider that host belongs to (a custom domain hosted at a provider);
4. known mail services by their MX hosts, for those ISPDB lacks (hosting companies' resold mail), each server
   checked to answer with TLS;
5. RFC 6186 SRV records;
6. the MX hosts themselves (the first two not of a big provider) answering IMAP 993 and SMTP 465/587 with a certificate
   valid for their name: hosting companies' shared servers (cPanel, DirectAdmin, Plesk) often serve all three;
7. guesses (imap., mail., smtp.<domain>) that answer with TLS on the standard ports.

Each step has a short timeout and the whole run one deadline. Only encrypted servers on the standard ports with
password sign-in are taken. What is found is kept per domain for a day; settings a person types in never are, so
nobody can point other people's sign-ins at their own server.
"""

import json
import logging
import smtplib
import time
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeVar, cast
from urllib.parse import quote, urlsplit

import anyio
import anyio.to_thread
import dns.asyncresolver
import dns.exception
import dns.name
import dns.resolver
import httpx2
from defusedxml import ElementTree
from dns.rdtypes.ANY.MX import MX
from dns.rdtypes.IN.SRV import SRV

from imap_mail_mcp.cimd import Resolver, system_resolver
from imap_mail_mcp.config import Endpoint, Security
from imap_mail_mcp.mail import MailError, close_quietly
from imap_mail_mcp.net import (
    EndpointError,
    FetchError,
    Kind,
    MailboxLogin,
    RemoteConnector,
    fetch_pinned,
    is_public,
    remote_endpoint,
)
from imap_mail_mcp.store import Store

log = logging.getLogger(__name__)
T = TypeVar("T")

DEADLINE = 20.0
HTTP_TIMEOUT = 6.0
DNS_TIMEOUT = 4.0
PROBE_TIMEOUT = 6.0
PARALLEL_PROBES = 16
CACHE_TTL = 24 * 3600
MAX_CONFIG_BYTES = 200_000
ISPDB = "https://autoconfig.thunderbird.net/v1.1/"
PASSWORD_AUTH = {"password-cleartext", "plain"}
PLACEHOLDERS = ("%EMAILADDRESS%", "%EMAILLOCALPART%", "%EMAILDOMAIN%")
IMAP_GUESSES = (("imap", 993), ("mail", 993), ("imap", 143), ("mail", 143))
SMTP_GUESSES = (("smtp", 465), ("mail", 465), ("smtp", 587), ("mail", 587))
MX_HOSTS_PROBED = 2
MX_PORTS: tuple[tuple[Kind, int], ...] = (("imap", 993), ("smtp", 465), ("smtp", 587))
SRV_NAMES: tuple[tuple[str, Kind, Security], ...] = (
    ("_imaps._tcp", "imap", "ssl"),
    ("_imap._tcp", "imap", "starttls"),
    ("_submissions._tcp", "smtp", "ssl"),
    ("_submission._tcp", "smtp", "starttls"),
)
# Mail services sold by hosting companies under the customer's own domain, by the suffix of their MX hosts, for
# those ISPDB has no entry for (or lists under another name). Checked against each provider's published settings
# (December 2026); the servers are still probed for TLS before they are taken.
KNOWN_MX: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("secureserver.net",), "imap.secureserver.net", "smtpout.secureserver.net"),  # GoDaddy Workspace Email
    (("privateemail.com", "jellyfish.systems"), "mail.privateemail.com", "mail.privateemail.com"),  # Namecheap
    (("titan.email",), "imap.titan.email", "smtp.titan.email"),  # Titan (Hostinger, Bluehost and others)
    (("hostinger.com",), "imap.hostinger.com", "smtp.hostinger.com"),  # Hostinger Email
    (("emailsrvr.com",), "secure.emailsrvr.com", "secure.emailsrvr.com"),  # Rackspace Email
)
# Second-level labels under a country code that are not a provider's own name (example.co.uk, example.com.pl).
_SHARED_SECOND_LEVEL = {"co", "com", "net", "org", "gov", "edu", "ac", "ne", "or", "gen", "biz", "info"}

Provider = Literal["microsoft", "proton", "google", "icloud", "yahoo", "fastmail"]
# Providers whose mailboxes take no password over IMAP: the sign-in page says so instead of asking for one.
UNSUPPORTED: tuple[Provider, ...] = ("microsoft", "proton")
_PROVIDER_DOMAINS: dict[Provider, tuple[str, ...]] = {
    "microsoft": ("outlook.com", "hotmail.com", "live.com", "msn.com", "office365.com", "outlook.office365.com"),
    "proton": ("proton.me", "protonmail.com", "protonmail.ch", "pm.me"),
    "google": ("gmail.com", "googlemail.com", "google.com"),
    "icloud": ("icloud.com", "me.com", "mac.com"),
    "yahoo": ("yahoo.com", "ymail.com", "rocketmail.com", "yahoodns.net"),
    "fastmail": ("fastmail.com", "fastmail.fm", "messagingengine.com"),
}


class Web(Protocol):
    async def get(self, url: str) -> bytes | None:
        """The body of a 200 answer; None for anything else."""
        ...


class Dns(Protocol):
    async def mx(self, domain: str) -> list[str]:
        """MX hosts, most preferred first; empty when there are none or the lookup fails."""
        ...

    async def srv(self, name: str) -> list[tuple[str, int]]:
        """SRV targets and ports in priority order; empty when there are none or the lookup fails."""
        ...


class Prober(Protocol):
    def reachable(self, kind: Kind, endpoint: Endpoint) -> bool:
        """The server answers with TLS (after STARTTLS where that is the port's way). Blocking."""
        ...


def domain_of(address: str) -> str:
    return address.rpartition("@")[2].lower()


def _on(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def provider_of(domain: str, hosts: tuple[str, ...] = ()) -> Provider | None:
    """The big provider behind a mail domain, from the domain itself, its MX hosts or its servers."""
    for name in (domain, *hosts):
        name = name.lower()
        for provider, domains in _PROVIDER_DOMAINS.items():
            if _on(name, domains):
                return provider
        if name.endswith(".protection.outlook.com") or _is_microsoft_consumer(name):
            return "microsoft"
        if name.startswith("yahoo.") or ".yahoo." in f".{name}":
            return "yahoo"
    return None


def _is_microsoft_consumer(domain: str) -> bool:
    """outlook.de, hotmail.co.uk, live.fr and the other national variants."""
    first, _, rest = domain.partition(".")
    return first in ("outlook", "hotmail", "live") and (
        len(rest) == 2 or rest in ("com", "co.uk", "com.au", "co.jp", "com.ar", "com.br", "com.mx")
    )


# --- results -------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ServerSettings:
    imap: Endpoint
    smtp: Endpoint
    # Login name; may hold %EMAILADDRESS%, %EMAILLOCALPART% and %EMAILDOMAIN%.
    username: str
    source: str

    def login(self, address: str) -> MailboxLogin:
        local, _, domain = address.partition("@")
        username = (
            self.username.replace("%EMAILADDRESS%", address)
            .replace("%EMAILLOCALPART%", local)
            .replace("%EMAILDOMAIN%", domain)
        )
        return MailboxLogin(address, username, self.imap, self.smtp)


@dataclass(frozen=True)
class Discovered:
    settings: ServerSettings | None
    # The best of each found, also when the other is missing: a start for settings typed in by hand.
    imap: Endpoint | None = None
    smtp: Endpoint | None = None
    mx: tuple[str, ...] = ()

    @property
    def provider(self) -> Provider | None:
        hosts = tuple(endpoint.host for endpoint in (self.imap, self.smtp) if endpoint) + self.mx
        return provider_of("", hosts) if hosts else None


@dataclass(frozen=True)
class Parsed:
    imap: Endpoint | None = None
    smtp: Endpoint | None = None
    username: str = "%EMAILADDRESS%"


@dataclass
class _Found:
    imap: Endpoint | None = None
    smtp: Endpoint | None = None
    username: str = "%EMAILADDRESS%"
    sources: list[str] = field(default_factory=list)
    mx: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return self.imap is not None and self.smtp is not None

    def take(self, parsed: Parsed, source: str) -> None:
        if self.imap is None and parsed.imap is not None:
            self.imap, self.username = parsed.imap, parsed.username
            self.sources.append(source)
        if self.smtp is None and parsed.smtp is not None:
            self.smtp = parsed.smtp
            self.sources.append(source)

    def result(self) -> Discovered:
        settings = None
        if self.imap is not None and self.smtp is not None:
            settings = ServerSettings(self.imap, self.smtp, self.username, "+".join(dict.fromkeys(self.sources)))
        return Discovered(settings, self.imap, self.smtp, self.mx)


# --- autoconfig XML ------------------------------------------------------------------------------------------


def parse_config(body: bytes | None, domain: str) -> Parsed:
    """Thunderbird's autoconfig format (also ISPDB's): the first usable IMAP and SMTP server."""
    if not body:
        return Parsed()
    try:
        root: Any = ElementTree.fromstring(body)
    except Exception:  # noqa: BLE001 - defusedxml refuses entities with its own exceptions; anything unparsable is none
        return Parsed()
    provider = root.find("emailProvider")
    if provider is None:
        return Parsed()
    imap: tuple[Endpoint, str] | None = None
    for server in provider.findall("incomingServer"):
        if server.get("type") == "imap" and imap is None:
            imap = _server(server, "imap", domain)
    smtp: tuple[Endpoint, str] | None = None
    for server in provider.findall("outgoingServer"):
        if server.get("type") == "smtp" and smtp is None:
            smtp = _server(server, "smtp", domain)
    return Parsed(imap[0] if imap else None, smtp[0] if smtp else None, imap[1] if imap else "%EMAILADDRESS%")


def _text(element: Any, name: str) -> str:
    child = element.find(name)
    return (child.text or "").strip() if child is not None else ""


def _server(element: Any, kind: Kind, domain: str) -> tuple[Endpoint, str] | None:
    socket_type = _text(element, "socketType").upper()
    if socket_type not in ("SSL", "STARTTLS"):
        return None
    methods = {(item.text or "").strip().lower() for item in element.findall("authentication")}
    if methods and not methods & PASSWORD_AUTH:
        return None
    host = _text(element, "hostname").replace("%EMAILDOMAIN%", domain)
    # A host name that depends on the person cannot be kept per domain.
    if "%" in host:
        return None
    username = _text(element, "username") or "%EMAILADDRESS%"
    if "%" in username.replace("%EMAILADDRESS%", "").replace("%EMAILLOCALPART%", "").replace("%EMAILDOMAIN%", ""):
        return None
    try:
        endpoint = remote_endpoint(
            kind, host, int(_text(element, "port")), "ssl" if socket_type == "SSL" else "starttls"
        )
    except (EndpointError, ValueError):
        return None
    return endpoint, username


def registrable(host: str) -> str:
    """The provider's own domain of a host, without the public suffix list: mx1.mail.example.co.uk is example.co.uk."""
    labels = host.lower().rstrip(".").split(".")
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in _SHARED_SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def provider_domains(mx: tuple[str, ...], domain: str) -> list[str]:
    """Where to look a hosted domain up in ISPDB: the first MX host without its first label, then its provider's
    domain (Thunderbird does the same)."""
    if not mx:
        return []
    host = mx[0]
    candidates = []
    labels = host.split(".")
    if len(labels) > 2:
        candidates.append(".".join(labels[1:]))
    candidates.append(registrable(host))
    return [name for name in dict.fromkeys(candidates) if name != domain and "." in name]


# --- the search ----------------------------------------------------------------------------------------------


class Discovery:
    def __init__(
        self,
        web: Web,
        dns: Dns,
        prober: Prober,
        store: Store,
        *,
        deadline: float = DEADLINE,
        cache_ttl: float = CACHE_TTL,
    ):
        self._web = web
        self._dns = dns
        self._prober = prober
        self._store = store
        self._deadline = deadline
        self._cache_ttl = cache_ttl
        # Probes hold worker threads for seconds; they get their own share so sign-ins cannot starve tool calls.
        self._probes = anyio.CapacityLimiter(PARALLEL_PROBES)

    async def mx(self, domain: str) -> tuple[str, ...]:
        """The domain's MX hosts, within the DNS timeout (empty when the lookup fails)."""
        return tuple(await self._bounded(self._dns.mx(domain), DNS_TIMEOUT, []))

    async def discover(self, address: str) -> Discovered:
        domain = domain_of(address)
        cached = self._cached(domain)
        if cached is not None:
            return cached
        found = _Found()
        with anyio.move_on_after(self._deadline):
            await self._run(address, domain, found)
        result = found.result()
        if result.settings is not None:
            self._remember(domain, result)
        log.info("discovery for %s: %s", domain, result.settings.source if result.settings else "nothing")
        return result

    async def _run(self, address: str, domain: str, found: _Found) -> None:
        mx_done = anyio.Event()

        async def lookup_mx() -> None:
            try:
                found.mx = tuple(await self._bounded(self._dns.mx(domain), DNS_TIMEOUT, []))
            finally:
                mx_done.set()

        async with anyio.create_task_group() as group:
            group.start_soon(lookup_mx)
            await self._steps(address, domain, found, mx_done)

    async def _steps(self, address: str, domain: str, found: _Found, mx_done: anyio.Event) -> None:
        own = [
            f"https://autoconfig.{domain}/mail/config-v1.1.xml?emailaddress={quote(address, safe='@')}",
            f"https://{domain}/.well-known/autoconfig/mail/config-v1.1.xml",
        ]
        for body in await self._get_all(own):
            found.take(parse_config(body, domain), "autoconfig")
        if found.complete:
            return
        found.take(parse_config(await self._get(ISPDB + domain), domain), "ispdb")
        if found.complete:
            return
        await mx_done.wait()
        if provider_of(domain, found.mx) in UNSUPPORTED:
            return
        for candidate in provider_domains(found.mx, domain):
            found.take(parse_config(await self._get(ISPDB + candidate), domain), "ispdb-mx")
            if found.complete:
                return
        found.take(await self._known_mx(found.mx, imap=found.imap is None, smtp=found.smtp is None), "known-mx")
        if found.complete:
            return
        found.take(await self._srv(domain), "srv")
        if found.complete:
            return
        found.take(await self._mx_hosts(found.mx, imap=found.imap is None, smtp=found.smtp is None), "mx-host")
        if found.complete:
            return
        found.take(await self._guess(domain, imap=found.imap is None, smtp=found.smtp is None), "guess")

    async def _bounded(self, call: Awaitable[T], seconds: float, default: T) -> T:
        with anyio.move_on_after(seconds):
            return await call
        return default

    async def _get(self, url: str) -> bytes | None:
        return await self._bounded(self._web.get(url), HTTP_TIMEOUT, None)

    async def _get_all(self, urls: list[str]) -> list[bytes | None]:
        bodies: list[bytes | None] = [None] * len(urls)

        async def one(index: int, url: str) -> None:
            bodies[index] = await self._get(url)

        async with anyio.create_task_group() as group:
            for index, url in enumerate(urls):
                group.start_soon(one, index, url)
        return bodies

    async def _srv(self, domain: str) -> Parsed:
        answers: dict[str, list[tuple[str, int]]] = {}

        async def one(prefix: str) -> None:
            answers[prefix] = await self._bounded(self._dns.srv(f"{prefix}.{domain}"), DNS_TIMEOUT, [])

        async with anyio.create_task_group() as group:
            for prefix, _, _ in SRV_NAMES:
                group.start_soon(one, prefix)
        chosen: dict[Kind, Endpoint] = {}
        for prefix, kind, security in SRV_NAMES:
            for target, port in answers.get(prefix, []):
                if kind in chosen:
                    break
                try:
                    chosen[kind] = remote_endpoint(kind, target, port, security)
                except EndpointError:
                    continue
        return Parsed(chosen.get("imap"), chosen.get("smtp"))

    async def _known_mx(self, mx: tuple[str, ...], *, imap: bool, smtp: bool) -> Parsed:
        service = next(
            (
                (imap_host, smtp_host)
                for host in mx
                for suffixes, imap_host, smtp_host in KNOWN_MX
                if _on(host.lower().rstrip("."), suffixes)
            ),
            None,
        )
        if service is None:
            return Parsed()
        imap_host, smtp_host = service
        candidates: list[tuple[Kind, Endpoint]] = []
        if imap:
            candidates.append(("imap", remote_endpoint("imap", imap_host, 993)))
        if smtp:
            candidates.append(("smtp", remote_endpoint("smtp", smtp_host, 465)))
        return await self._first_answering(candidates)

    async def _mx_hosts(self, mx: tuple[str, ...], *, imap: bool, smtp: bool) -> Parsed:
        """The MX hosts as mail servers. The probe verifies the certificate for the host's own name, so only a
        server really named so is taken; big providers' MX hosts never serve IMAP and were handled before."""
        hosts = [host for host in mx if provider_of(host) is None][:MX_HOSTS_PROBED]
        candidates: list[tuple[Kind, Endpoint]] = []
        for host in hosts:
            for kind, port in MX_PORTS:
                if (kind == "imap" and imap) or (kind == "smtp" and smtp):
                    try:
                        candidates.append((kind, remote_endpoint(kind, host, port)))
                    except EndpointError:
                        break
        return await self._first_answering(candidates)

    async def _guess(self, domain: str, *, imap: bool, smtp: bool) -> Parsed:
        candidates: list[tuple[Kind, Endpoint]] = []
        if imap:
            candidates += [("imap", remote_endpoint("imap", f"{name}.{domain}", port)) for name, port in IMAP_GUESSES]
        if smtp:
            candidates += [("smtp", remote_endpoint("smtp", f"{name}.{domain}", port)) for name, port in SMTP_GUESSES]
        return await self._first_answering(candidates)

    async def _first_answering(self, candidates: list[tuple[Kind, Endpoint]]) -> Parsed:
        """Probes every candidate at once; the first in the list that answers wins for each kind."""
        if not candidates:
            return Parsed()
        answered: set[tuple[Kind, Endpoint]] = set()

        async def probe(kind: Kind, endpoint: Endpoint) -> None:
            with anyio.move_on_after(PROBE_TIMEOUT):
                if await anyio.to_thread.run_sync(
                    self._prober.reachable, kind, endpoint, abandon_on_cancel=True, limiter=self._probes
                ):
                    answered.add((kind, endpoint))

        async with anyio.create_task_group() as group:
            for kind, endpoint in candidates:
                group.start_soon(probe, kind, endpoint)
        first: dict[Kind, Endpoint] = {}
        for kind, endpoint in candidates:
            if (kind, endpoint) in answered:
                first.setdefault(kind, endpoint)
        return Parsed(first.get("imap"), first.get("smtp"))

    # --- cache -------------------------------------------------------------------------------------------

    def _cached(self, domain: str) -> Discovered | None:
        row = self._store.one(
            "select found from discovery_cache where domain = ? and expires_at > ?", (domain, time.time())
        )
        if row is None:
            return None
        data = json.loads(row["found"])
        imap, smtp = Endpoint(**data["imap"]), Endpoint(**data["smtp"])
        settings = ServerSettings(imap, smtp, data["username"], data["source"])
        return Discovered(settings, imap, smtp, tuple(data["mx"]))

    def _remember(self, domain: str, result: Discovered) -> None:
        settings = result.settings
        assert settings is not None
        found = {
            "imap": vars(settings.imap),
            "smtp": vars(settings.smtp),
            "username": settings.username,
            "source": settings.source,
            "mx": list(result.mx),
        }
        now = time.time()
        self._store.execute("delete from discovery_cache where expires_at < ?", (now,))
        self._store.execute(
            "insert into discovery_cache (domain, found, expires_at) values (?, ?, ?)"
            " on conflict (domain) do update set found = excluded.found, expires_at = excluded.expires_at",
            (domain, json.dumps(found), now + self._cache_ttl),
        )


# --- the real network ----------------------------------------------------------------------------------------


class PublicWeb:
    """HTTPS GET from public addresses only, without redirects, a small body and one deadline per request."""

    def __init__(self, http: httpx2.AsyncClient, resolver: Resolver = system_resolver):
        self._http = http
        self._resolver = resolver

    async def get(self, url: str) -> bytes | None:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.port not in (None, 443):
            return None
        try:
            with anyio.fail_after(DNS_TIMEOUT):
                addresses = await self._resolver(parts.hostname)
        except (OSError, TimeoutError, UnicodeError):
            return None
        if not addresses or not all(is_public(address) for address in addresses):
            return None
        try:
            fetched = await fetch_pinned(
                self._http,
                url,
                addresses[0],
                timeout=HTTP_TIMEOUT,
                max_bytes=MAX_CONFIG_BYTES,
                accept="application/xml, text/xml",
            )
        except FetchError as error:
            log.debug("discovery: %s", error)
            return None
        return fetched.body if fetched.status == 200 else None


class SystemDns:
    """MX and SRV through the system's resolvers (dnspython)."""

    def __init__(self, timeout: float = DNS_TIMEOUT):
        self._timeout = timeout
        self._resolver: dns.asyncresolver.Resolver | None = None

    def _get(self) -> dns.asyncresolver.Resolver | None:
        if self._resolver is None:
            try:
                self._resolver = dns.asyncresolver.Resolver()
            except dns.resolver.NoResolverConfiguration:
                log.error("no DNS resolver configured; MX and SRV lookups are skipped")
                return None
        return self._resolver

    async def mx(self, domain: str) -> list[str]:
        resolver = self._get()
        if resolver is None:
            return []
        try:
            answer = await resolver.resolve(domain, "MX", lifetime=self._timeout)
        except dns.exception.DNSException:
            return []
        records = sorted((cast(MX, record) for record in answer), key=lambda record: record.preference)
        return [
            record.exchange.to_text(omit_final_dot=True).lower()
            for record in records
            if record.exchange != dns.name.root
        ]

    async def srv(self, name: str) -> list[tuple[str, int]]:
        resolver = self._get()
        if resolver is None:
            return []
        try:
            answer = await resolver.resolve(name, "SRV", lifetime=self._timeout)
        except dns.exception.DNSException:
            return []
        records = sorted((cast(SRV, record) for record in answer), key=lambda record: (record.priority, -record.weight))
        return [
            (record.target.to_text(omit_final_dot=True).lower(), int(record.port))
            for record in records
            if record.target != dns.name.root
        ]


class ConnectorProber:
    def __init__(self, connector: RemoteConnector):
        self._connector = connector

    def reachable(self, kind: Kind, endpoint: Endpoint) -> bool:
        try:
            if kind == "imap":
                close_quietly(self._connector.imap(endpoint, PROBE_TIMEOUT))
            else:
                client = self._connector.smtp(endpoint, PROBE_TIMEOUT)
                try:
                    client.quit()
                except (OSError, smtplib.SMTPException):
                    client.close()
        except (MailError, OSError, smtplib.SMTPException):
            return False
        return True
