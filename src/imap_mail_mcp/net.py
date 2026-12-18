"""Connections to mail servers on the internet (remote mode), and the public-address check they share with cimd.

A remote mailbox's servers come from the person or from discovery, so they are untrusted input. The connector accepts
only host names (no IP literals) and only encrypted connections on the standard ports. Every connection first resolves
the host, refuses non-public addresses (the service's own network, loopback, link-local and the like), then connects
to the very address it checked, so a second DNS answer cannot point it elsewhere, while TLS still verifies the
certificate for the host name.
"""

import imaplib
import ipaddress
import re
import smtplib
import socket
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import anyio
import httpx2
from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError
from imapclient.tls import IMAP4_TLS

from imap_mail_mcp.config import Endpoint, Security
from imap_mail_mcp.mail import MailError, MailServerUnavailable, close_quietly

Kind = Literal["imap", "smtp"]
SockAddr = tuple[str, int]
# getaddrinfo's answer for (host, port): the addresses to connect to, with their ports.
Lookup = Callable[[str, int], list[SockAddr]]
# Opens a TCP connection to an address the guard checked; the argument is the connect timeout.
Opener = Callable[[float | None], socket.socket]

REMOTE_PORTS: dict[Kind, dict[int, Security]] = {
    "imap": {993: "ssl", 143: "starttls"},
    "smtp": {465: "ssl", 587: "starttls"},
}
_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class EndpointError(MailError):
    """Server settings the connector does not accept: the message says what is allowed."""


@dataclass(frozen=True)
class MailboxLogin:
    """How to open one remote mailbox: its address, the login name and both servers."""

    address: str
    username: str
    imap: Endpoint
    smtp: Endpoint


def is_public(address: str) -> bool:
    """A globally routable unicast address. IPv6 forms that carry an IPv4 address (mapped, 6to4, Teredo, NAT64)
    count only when that IPv4 address is public."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            return is_public(str(embedded))
    return ip.is_global and not (
        ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local or ip.is_private or ip.is_unspecified
    )


def is_host_name(name: str) -> bool:
    if len(name) > 253 or "." not in name:
        return False
    try:
        ipaddress.ip_address(name.strip("[]"))
        return False
    except ValueError:
        pass
    labels = name.split(".")
    return all(_LABEL.match(label) for label in labels) and not labels[-1].isdigit()


def allowed_ports(kind: Kind) -> str:
    return ", ".join(f"{port} ({security.upper()})" for port, security in REMOTE_PORTS[kind].items())


def remote_endpoint(kind: Kind, host: str, port: int, security: Security | None = None) -> Endpoint:
    """A server a remote mailbox may use; raises EndpointError for anything else. Without `security`, the port's."""
    name = host.strip().lower().rstrip(".")
    if not is_host_name(name):
        raise EndpointError(f"{kind.upper()} server: '{host}' is not a server name such as {kind}.example.com")
    expected = REMOTE_PORTS[kind].get(port)
    if expected is None or (security is not None and security != expected):
        raise EndpointError(f"{kind.upper()} server {name}: only encrypted connections on {allowed_ports(kind)}")
    return Endpoint(name, port, expected)


def system_lookup(host: str, port: int) -> list[SockAddr]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys((str(info[4][0]), int(info[4][1])) for info in infos))


class ConnectionGuard:
    def __init__(self, *, allow_private: bool = False, lookup: Lookup = system_lookup):
        self._allow_private = allow_private
        self._lookup = lookup

    def addresses(self, kind: Kind, endpoint: Endpoint) -> list[SockAddr]:
        if REMOTE_PORTS[kind].get(endpoint.port) != endpoint.security or not is_host_name(endpoint.host):
            raise EndpointError(
                f"{kind.upper()} server {endpoint}: only encrypted connections on {allowed_ports(kind)}"
            )
        try:
            found = self._lookup(endpoint.host, endpoint.port)
        except (OSError, UnicodeError) as error:
            raise MailServerUnavailable(f"the mail server {endpoint.host} cannot be found ({error})") from error
        if not found:
            raise MailServerUnavailable(f"the mail server {endpoint.host} cannot be found")
        if not self._allow_private and not all(is_public(address) for address, _ in found):
            raise EndpointError(
                f"{endpoint.host} points to a non-public address; the connector connects only to mail servers on the "
                "internet"
            )
        return found

    def connect(self, kind: Kind, endpoint: Endpoint, timeout: float | None) -> socket.socket:
        last: OSError | None = None
        for address in self.addresses(kind, endpoint):
            try:
                return socket.create_connection(address, timeout=timeout)
            except OSError as error:
                last = error
        raise MailServerUnavailable(f"the mail server {endpoint} does not answer ({last})")


# --- IMAP and SMTP over a checked address --------------------------------------------------------------------


class _PinnedTLS(IMAP4_TLS):  # type: ignore[misc]
    def __init__(self, host: str, port: int, context: ssl.SSLContext, timeout: float | None, opener: Opener):
        self._opener = opener
        super().__init__(host, port, context, timeout)

    def _create_socket(self, timeout: float | None = None) -> socket.socket:
        sock = self._opener(timeout if timeout is not None else self._timeout)
        wrapped: socket.socket = self.ssl_context.wrap_socket(sock, server_hostname=self.host)
        return wrapped


class _PinnedPlain(imaplib.IMAP4):
    """Before STARTTLS; imaplib's starttls then verifies the certificate for `host`."""

    def __init__(self, host: str, port: int, timeout: float | None, opener: Opener):
        self._opener = opener
        self._connect_timeout = timeout
        super().__init__(host, port, timeout=timeout)

    def _create_socket(self, timeout: float | None = None) -> socket.socket:
        return self._opener(timeout if timeout is not None else self._connect_timeout)


class _PinnedIMAPClient(IMAPClient):  # type: ignore[misc]
    def __init__(self, endpoint: Endpoint, opener: Opener, context: ssl.SSLContext, timeout: float):
        self._opener = opener
        super().__init__(
            endpoint.host, port=endpoint.port, ssl=endpoint.security == "ssl", ssl_context=context, timeout=timeout
        )

    def _create_IMAP4(self) -> imaplib.IMAP4:  # imapclient's hook that makes the connection
        connect_timeout = getattr(self._timeout, "connect", None)
        if self.ssl:
            return _PinnedTLS(self.host, self.port, self.ssl_context, connect_timeout, self._opener)
        return _PinnedPlain(self.host, self.port, connect_timeout, self._opener)


class _PinnedSMTP(smtplib.SMTP):
    def __init__(self, opener: Opener, host: str, port: int, *, local_hostname: str | None, timeout: float):
        self._opener = opener
        super().__init__(host, port, local_hostname=local_hostname, timeout=timeout)

    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        return self._opener(timeout)


class _PinnedSMTPSSL(smtplib.SMTP_SSL):
    def __init__(
        self,
        opener: Opener,
        host: str,
        port: int,
        *,
        context: ssl.SSLContext,
        local_hostname: str | None,
        timeout: float,
    ):
        self._opener = opener
        super().__init__(host, port, local_hostname=local_hostname, context=context, timeout=timeout)

    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        return self.context.wrap_socket(self._opener(timeout), server_hostname=host)


def remote_tls(verify: bool) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


class RemoteConnector:
    """Opens connections to a remote mailbox's servers, through the guard. Blocking: call it in a worker thread."""

    def __init__(self, guard: ConnectionGuard, *, tls_verify: bool = True, ehlo_name: str | None = None):
        self._guard = guard
        self._tls_verify = tls_verify
        self._ehlo_name = ehlo_name

    def imap(self, endpoint: Endpoint, timeout: float) -> Any:
        """A connected IMAPClient (TLS already up), not yet logged in."""
        context = remote_tls(self._tls_verify)

        def opener(connect_timeout: float | None) -> socket.socket:
            return self._guard.connect("imap", endpoint, connect_timeout)

        try:
            client = _PinnedIMAPClient(endpoint, opener, context, timeout)
        except MailError:
            raise
        except ssl.SSLError as error:
            raise MailServerUnavailable(f"TLS with {endpoint} failed ({error.reason or error})") from error
        except (OSError, IMAPClientError, imaplib.IMAP4.error) as error:
            raise MailServerUnavailable(f"the mail server {endpoint} does not answer ({error})") from error
        if endpoint.security == "starttls":
            try:
                client.starttls(context)
            except ssl.SSLError as error:
                close_quietly(client)
                raise MailServerUnavailable(f"TLS with {endpoint} failed ({error.reason or error})") from error
            except (OSError, IMAPClientError, imaplib.IMAP4.error) as error:
                close_quietly(client)
                raise MailServerUnavailable(f"{endpoint} does not offer STARTTLS ({error})") from error
        client.normalise_times = False
        return client

    def smtp(self, endpoint: Endpoint, timeout: float) -> smtplib.SMTP:
        """A connected SMTP client (TLS already up, EHLO sent), not yet logged in."""
        context = remote_tls(self._tls_verify)

        def opener(connect_timeout: float | None) -> socket.socket:
            return self._guard.connect("smtp", endpoint, connect_timeout)

        try:
            if endpoint.security == "ssl":
                return _PinnedSMTPSSL(
                    opener,
                    endpoint.host,
                    endpoint.port,
                    context=context,
                    local_hostname=self._ehlo_name,
                    timeout=timeout,
                )
            client = _PinnedSMTP(opener, endpoint.host, endpoint.port, local_hostname=self._ehlo_name, timeout=timeout)
        except MailError:
            raise
        except ssl.SSLError as error:
            raise MailServerUnavailable(f"TLS with {endpoint} failed ({error.reason or error})") from error
        except (OSError, smtplib.SMTPException) as error:
            raise MailServerUnavailable(f"the mail server {endpoint} does not answer ({error})") from error
        try:
            client.starttls(context=context)
            client.ehlo()
        except (OSError, smtplib.SMTPException) as error:
            client.close()
            raise MailServerUnavailable(f"STARTTLS with {endpoint} failed ({error})") from error
        return client


# --- HTTPS to a checked address -------------------------------------------------------------------------------


class FetchError(Exception):
    pass


@dataclass(frozen=True)
class Fetched:
    status: int
    headers: httpx2.Headers
    body: bytes


async def fetch_pinned(
    http: httpx2.AsyncClient, url: str, address: str, *, timeout: float, max_bytes: int, accept: str
) -> Fetched:
    """GET `url` from `address` (already checked) without redirects; Host and SNI keep the URL's name. The whole
    request has one deadline: httpx's own timeout restarts with every chunk."""
    parts = urlsplit(url)
    literal = f"[{address}]" if ":" in address else address
    pinned = urlunsplit(("https", f"{literal}:{parts.port}" if parts.port else literal, parts.path, parts.query, ""))
    try:
        with anyio.fail_after(timeout):
            async with http.stream(
                "GET",
                pinned,
                headers={"Accept": accept, "Host": parts.netloc},
                extensions={"sni_hostname": parts.hostname},
                timeout=timeout,
                follow_redirects=False,
            ) as response:
                body = bytearray()
                if response.status_code == 200:
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > max_bytes:
                            raise FetchError(f"{parts.hostname}: answer larger than {max_bytes} bytes")
                return Fetched(response.status_code, response.headers, bytes(body))
    except TimeoutError as error:
        raise FetchError(f"{parts.hostname}: no answer in {timeout:.0f} s") from error
    except httpx2.HTTPError as error:
        raise FetchError(f"{parts.hostname}: {type(error).__name__}") from error
