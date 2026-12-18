"""Finding a mailbox's servers from its address, with hand-written fakes for HTTP, DNS and the TLS probe."""

import time
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest

from imap_mail_mcp.config import Endpoint
from imap_mail_mcp.discovery import ISPDB, Discovery, parse_config, provider_domains, provider_of, registrable
from imap_mail_mcp.net import Kind
from imap_mail_mcp.store import Store

pytestmark = pytest.mark.anyio


@dataclass
class FakeWeb:
    pages: dict[str, bytes] = field(default_factory=dict)
    asked: list[str] = field(default_factory=list)
    hang: bool = False

    async def get(self, url: str) -> bytes | None:
        self.asked.append(url)
        if self.hang:
            await anyio.sleep(3600)
        return self.pages.get(url)


@dataclass
class FakeDns:
    mx_records: dict[str, list[str]] = field(default_factory=dict)
    srv_records: dict[str, list[tuple[str, int]]] = field(default_factory=dict)
    asked: list[str] = field(default_factory=list)

    async def mx(self, domain: str) -> list[str]:
        self.asked.append(f"MX {domain}")
        return self.mx_records.get(domain, [])

    async def srv(self, name: str) -> list[tuple[str, int]]:
        self.asked.append(f"SRV {name}")
        return self.srv_records.get(name, [])


@dataclass
class FakeProber:
    answering: set[tuple[Kind, str, int]] = field(default_factory=set)
    asked: list[tuple[Kind, str, int]] = field(default_factory=list)

    def reachable(self, kind: Kind, endpoint: Endpoint) -> bool:
        self.asked.append((kind, endpoint.host, endpoint.port))
        return (kind, endpoint.host, endpoint.port) in self.answering


def config(incoming: str, outgoing: str) -> bytes:
    return f"""<?xml version="1.0"?>
<clientConfig version="1.1"><emailProvider id="provider.test">
<domain>provider.test</domain>{incoming}{outgoing}
</emailProvider></clientConfig>""".encode()


def server(
    kind: str,
    tag: str,
    host: str,
    port: int,
    socket: str,
    username: str = "%EMAILADDRESS%",
    auth: str = "password-cleartext",
) -> str:
    return (
        f'<{tag} type="{kind}"><hostname>{host}</hostname><port>{port}</port><socketType>{socket}</socketType>'
        f"<username>{username}</username><authentication>{auth}</authentication></{tag}>"
    )


IMAP_SSL = server("imap", "incomingServer", "imap.provider.test", 993, "SSL")
SMTP_SSL = server("smtp", "outgoingServer", "smtp.provider.test", 465, "SSL")


def discovery(
    tmp_path: Path, web: FakeWeb, dns: FakeDns | None = None, prober: FakeProber | None = None, **options: float
) -> Discovery:
    return Discovery(web, dns or FakeDns(), prober or FakeProber(), Store(tmp_path / "state.sqlite3"), **options)


async def test_the_domains_own_autoconfig_with_placeholders(tmp_path: Path) -> None:
    incoming = server("imap", "incomingServer", "mail.%EMAILDOMAIN%", 143, "STARTTLS", username="%EMAILLOCALPART%")
    outgoing = server("smtp", "outgoingServer", "smtp.%EMAILDOMAIN%", 587, "STARTTLS", username="%EMAILLOCALPART%")
    web = FakeWeb(
        {"https://autoconfig.example.org/mail/config-v1.1.xml?emailaddress=jan@example.org": config(incoming, outgoing)}
    )
    found = await discovery(tmp_path, web).discover("jan@example.org")
    assert found.settings is not None and found.settings.source == "autoconfig"
    login = found.settings.login("jan@example.org")
    assert login.username == "jan"
    assert login.imap == Endpoint("mail.example.org", 143, "starttls")
    assert login.smtp == Endpoint("smtp.example.org", 587, "starttls")
    # The well-known location is asked at the same time; ISPDB is not needed.
    assert "https://example.org/.well-known/autoconfig/mail/config-v1.1.xml" in web.asked
    assert not any(url.startswith(ISPDB) for url in web.asked)


def test_plain_text_and_oauth_only_servers_are_refused() -> None:
    plain_first = config(
        server("imap", "incomingServer", "imap.provider.test", 143, "plain") + IMAP_SSL,
        server("smtp", "outgoingServer", "smtp.provider.test", 25, "plain") + SMTP_SSL,
    )
    parsed = parse_config(plain_first, "example.org")
    assert parsed.imap == Endpoint("imap.provider.test", 993, "ssl")
    assert parsed.smtp == Endpoint("smtp.provider.test", 465, "ssl")

    assert (
        parse_config(config(server("imap", "incomingServer", "imap.provider.test", 143, "plain"), ""), "x.org").imap
        is None
    )
    oauth_only = server("imap", "incomingServer", "imap.provider.test", 993, "SSL", auth="OAuth2")
    assert parse_config(config(oauth_only, ""), "example.org").imap is None
    # Encrypted, but not on a port the connector uses.
    odd_port = server("smtp", "outgoingServer", "smtp.provider.test", 2525, "STARTTLS")
    assert parse_config(config("", odd_port), "example.org").smtp is None
    # A server name that depends on the person cannot be kept per domain.
    personal = server("imap", "incomingServer", "%EMAILLOCALPART%.provider.test", 993, "SSL")
    assert parse_config(config(personal, ""), "example.org").imap is None
    assert parse_config(b"<not xml", "example.org").imap is None
    entities = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><clientConfig>&a;</clientConfig>'
    assert parse_config(entities, "example.org").imap is None


async def test_ispdb_when_the_domain_has_no_file(tmp_path: Path) -> None:
    web = FakeWeb({ISPDB + "example.org": config(IMAP_SSL, SMTP_SSL)})
    found = await discovery(tmp_path, web).discover("jan@example.org")
    assert found.settings is not None and found.settings.source == "ispdb"
    assert found.settings.login("jan@example.org").username == "jan@example.org"


async def test_a_custom_domain_hosted_at_a_provider_through_its_mx(tmp_path: Path) -> None:
    web = FakeWeb({ISPDB + "provider.test": config(IMAP_SSL, SMTP_SSL)})
    dns = FakeDns(mx_records={"example.org": ["mx1.mail.provider.test"]})
    found = await discovery(tmp_path, web, dns).discover("jan@example.org")
    assert found.settings is not None and found.settings.source == "ispdb-mx"
    assert found.settings.imap.host == "imap.provider.test"
    assert ISPDB + "mail.provider.test" in web.asked  # the MX host without its first label comes first
    assert found.mx == ("mx1.mail.provider.test",)


async def test_srv_records(tmp_path: Path) -> None:
    dns = FakeDns(
        srv_records={
            "_imaps._tcp.example.org": [("imap.provider.test", 993)],
            "_submission._tcp.example.org": [("smtp.provider.test", 587)],
            # Not a port the connector uses for SSL: skipped.
            "_submissions._tcp.example.org": [("smtp.provider.test", 2465)],
        }
    )
    found = await discovery(tmp_path, FakeWeb(), dns).discover("jan@example.org")
    assert found.settings is not None and found.settings.source == "srv"
    assert found.settings.imap == Endpoint("imap.provider.test", 993, "ssl")
    assert found.settings.smtp == Endpoint("smtp.provider.test", 587, "starttls")


async def test_guesses_that_answer_with_tls(tmp_path: Path) -> None:
    prober = FakeProber(
        {("imap", "mail.example.org", 993), ("smtp", "mail.example.org", 465), ("smtp", "smtp.example.org", 587)}
    )
    found = await discovery(tmp_path, FakeWeb(), FakeDns(), prober).discover("jan@example.org")
    assert found.settings is not None and found.settings.source == "guess"
    assert found.settings.imap == Endpoint("mail.example.org", 993, "ssl")
    # The first in Thunderbird's order wins: SSL before STARTTLS.
    assert found.settings.smtp == Endpoint("mail.example.org", 465, "ssl")
    assert {host for _, host, _ in prober.asked} == {"imap.example.org", "mail.example.org", "smtp.example.org"}


async def test_the_mx_host_itself_serves_imap_and_smtp(tmp_path: Path) -> None:
    """A domain on a hosting company's shared server: no autoconfig, ISPDB or SRV, but its MX host answers IMAP and
    SMTP with its own certificate. Found before the imap./mail. guesses; the first MX host that answers wins."""
    dns = FakeDns(
        mx_records={"example.org": ["server123.hosting.test", "server124.hosting.test", "backup.hosting.test"]}
    )
    prober = FakeProber(
        {
            ("imap", "server124.hosting.test", 993),
            ("smtp", "server124.hosting.test", 587),
            ("imap", "server123.hosting.test", 993),
            ("smtp", "server123.hosting.test", 465),
            ("imap", "mail.example.org", 993),
            ("smtp", "mail.example.org", 465),
        }
    )
    found = await discovery(tmp_path, FakeWeb(), dns, prober).discover("jan@example.org")
    assert found.settings is not None and found.settings.source == "mx-host"
    assert found.settings.imap == Endpoint("server123.hosting.test", 993, "ssl")
    assert found.settings.smtp == Endpoint("server123.hosting.test", 465, "ssl")
    probed = {host for _, host, _ in prober.asked}
    # At most two MX hosts, and the guesses were not needed.
    assert "backup.hosting.test" not in probed and "mail.example.org" not in probed


async def test_mx_hosts_of_big_providers_are_not_probed(tmp_path: Path) -> None:
    dns = FakeDns(mx_records={"example.org": ["aspmx.l.google.com", "mx.hosting.test"]})
    prober = FakeProber({("imap", "mx.hosting.test", 993), ("smtp", "mx.hosting.test", 587)})
    found = await discovery(tmp_path, FakeWeb(), dns, prober).discover("jan@example.org")
    assert found.settings is not None and found.settings.imap == Endpoint("mx.hosting.test", 993, "ssl")
    assert found.settings.smtp == Endpoint("mx.hosting.test", 587, "starttls")
    assert not any("google" in host for _, host, _ in prober.asked)


async def test_an_mx_host_that_does_not_answer_falls_back_to_the_guesses(tmp_path: Path) -> None:
    dns = FakeDns(mx_records={"example.org": ["mx.hosting.test"]})
    prober = FakeProber({("imap", "imap.example.org", 993), ("smtp", "smtp.example.org", 465)})
    found = await discovery(tmp_path, FakeWeb(), dns, prober).discover("jan@example.org")
    assert found.settings is not None and found.settings.source == "guess"
    assert ("imap", "mx.hosting.test", 993) in prober.asked


async def test_a_partial_result_is_completed_by_later_steps(tmp_path: Path) -> None:
    web = FakeWeb({ISPDB + "example.org": config(IMAP_SSL, "")})
    prober = FakeProber({("smtp", "smtp.example.org", 587)})
    found = await discovery(tmp_path, web, FakeDns(), prober).discover("jan@example.org")
    assert found.settings is not None and found.settings.source == "ispdb+guess"
    assert found.settings.imap.host == "imap.provider.test"
    assert found.settings.smtp == Endpoint("smtp.example.org", 587, "starttls")
    # Only SMTP was still missing, so only SMTP was probed.
    assert all(kind == "smtp" for kind, _, _ in prober.asked)


async def test_nothing_found(tmp_path: Path) -> None:
    found = await discovery(tmp_path, FakeWeb()).discover("jan@example.org")
    assert found.settings is None and found.imap is None and found.smtp is None


async def test_results_are_kept_for_a_day_and_misses_are_not(tmp_path: Path) -> None:
    web = FakeWeb({ISPDB + "example.org": config(IMAP_SSL, SMTP_SSL)})
    finder = discovery(tmp_path, web)
    first = await finder.discover("jan@example.org")
    web.asked.clear()
    web.pages.clear()
    again = await finder.discover("anna@example.org")
    assert again.settings == first.settings and web.asked == []

    other = tmp_path / "other"
    other.mkdir()
    misses = FakeWeb()
    finder = discovery(other, misses)
    await finder.discover("jan@example.net")
    asked = len(misses.asked)
    await finder.discover("jan@example.net")
    assert len(misses.asked) == 2 * asked


async def test_an_expired_result_is_looked_up_again(tmp_path: Path) -> None:
    web = FakeWeb({ISPDB + "example.org": config(IMAP_SSL, SMTP_SSL)})
    finder = discovery(tmp_path, web, cache_ttl=0.05)
    await finder.discover("jan@example.org")
    time.sleep(0.1)
    web.asked.clear()
    await finder.discover("jan@example.org")
    assert ISPDB + "example.org" in web.asked


async def test_a_microsoft_mx_stops_the_search(tmp_path: Path) -> None:
    dns = FakeDns(mx_records={"example.org": ["example-org.mail.protection.outlook.com"]})
    prober = FakeProber()
    found = await discovery(tmp_path, FakeWeb(), dns, prober).discover("jan@example.org")
    assert found.settings is None and found.provider == "microsoft"
    assert prober.asked == [] and not any(name.startswith("SRV") for name in dns.asked)


@pytest.mark.parametrize(
    ("mx", "imap", "smtp"),
    [
        ("smtp.secureserver.net", "imap.secureserver.net", "smtpout.secureserver.net"),
        ("mx1.privateemail.com", "mail.privateemail.com", "mail.privateemail.com"),
        ("mx1.jellyfish.systems", "mail.privateemail.com", "mail.privateemail.com"),
        ("mx1.titan.email", "imap.titan.email", "smtp.titan.email"),
        ("mx2.hostinger.com", "imap.hostinger.com", "smtp.hostinger.com"),
        ("mx1.emailsrvr.com.", "secure.emailsrvr.com", "secure.emailsrvr.com"),
    ],
)
async def test_known_mail_services_by_their_mx(tmp_path: Path, mx: str, imap: str, smtp: str) -> None:
    """A hosting company's resold mail under the customer's domain, without autoconfig or an ISPDB entry."""
    dns = FakeDns(mx_records={"example.org": [mx]})
    prober = FakeProber({("imap", imap, 993), ("smtp", smtp, 465)})
    found = await discovery(tmp_path, FakeWeb(), dns, prober).discover("jan@example.org")
    assert found.settings is not None and found.settings.source == "known-mx"
    assert (found.settings.imap.host, found.settings.imap.port) == (imap, 993)
    assert (found.settings.smtp.host, found.settings.smtp.port) == (smtp, 465)


async def test_a_known_service_that_does_not_answer_is_not_taken(tmp_path: Path) -> None:
    dns = FakeDns(mx_records={"example.org": ["mx1.titan.email"]})
    found = await discovery(tmp_path, FakeWeb(), dns, FakeProber()).discover("jan@example.org")
    assert found.settings is None


async def test_a_proton_mx_stops_the_search(tmp_path: Path) -> None:
    dns = FakeDns(mx_records={"example.org": ["mail.protonmail.ch", "mailsec.protonmail.ch"]})
    prober = FakeProber()
    found = await discovery(tmp_path, FakeWeb(), dns, prober).discover("jan@example.org")
    assert found.settings is None and found.provider == "proton"
    assert prober.asked == []


async def test_the_whole_search_has_a_deadline(tmp_path: Path) -> None:
    started = time.monotonic()
    found = await discovery(tmp_path, FakeWeb(hang=True), deadline=0.5).discover("jan@example.org")
    assert found.settings is None
    assert time.monotonic() - started < 2


def test_providers_and_registrable_domains() -> None:
    assert provider_of("outlook.com") == provider_of("hotmail.co.uk") == provider_of("live.fr") == "microsoft"
    assert provider_of("example.org", ("example-org.mail.protection.outlook.com",)) == "microsoft"
    assert provider_of("example.org", ("aspmx.l.google.com",)) == "google"
    assert provider_of("gmail.com") == "google"
    assert provider_of("me.com") == "icloud"
    assert provider_of("example.org", ("mta5.am0.yahoodns.net",)) == "yahoo"
    assert provider_of("fastmail.fm") == provider_of("example.org", ("in1-smtp.messagingengine.com",)) == "fastmail"
    assert provider_of("example.org", ("mx1.provider.test",)) is None
    assert provider_of("proton.me") == provider_of("pm.me") == "proton"
    assert registrable("mx1.mail.example.co.uk") == "example.co.uk"
    assert registrable("aspmx.l.google.com") == "google.com"
    assert provider_domains(("mx1.mail.provider.test",), "example.org") == ["mail.provider.test", "provider.test"]
