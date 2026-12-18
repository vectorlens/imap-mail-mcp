"""The connection guard of remote mode: public addresses only, the checked address is the one connected to, only
encrypted connections on the standard ports, and certificates verified for the server's name."""

import socket
from pathlib import Path

import pytest

from imap_mail_mcp.config import Endpoint
from imap_mail_mcp.mail import MailServerUnavailable
from imap_mail_mcp.net import (
    ConnectionGuard,
    EndpointError,
    Lookup,
    RemoteConnector,
    SockAddr,
    is_host_name,
    is_public,
    remote_endpoint,
)

IMAP = Endpoint("imap.provider.test", 993, "ssl")

NOT_PUBLIC = [
    "127.0.0.1",
    "10.1.2.3",
    "172.16.0.1",
    "192.168.1.1",
    "169.254.169.254",
    "100.64.0.1",  # carrier-grade NAT
    "0.0.0.0",
    "224.0.0.1",
    "240.0.0.1",
    "255.255.255.255",
    "192.0.2.10",  # documentation
    "::1",
    "::",
    "fe80::1",
    "fc00::1",
    "fd12:3456::1",  # unique local
    "ff02::1",
    "::ffff:10.0.0.1",  # IPv4-mapped private
    "::ffff:127.0.0.1",
    "2002:a00:1::1",  # 6to4 of 10.0.0.1
    "64:ff9b::a00:1",  # NAT64 of 10.0.0.1
    "2001:db8::1",
    "not an address",
]
PUBLIC = ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8", "2002:808:808::1"]


@pytest.mark.parametrize("address", NOT_PUBLIC)
def test_non_public_addresses(address: str) -> None:
    assert not is_public(address)


@pytest.mark.parametrize("address", PUBLIC)
def test_public_addresses(address: str) -> None:
    assert is_public(address)


def lookup_of(answers: dict[str, list[SockAddr]]) -> Lookup:
    def lookup(host: str, port: int) -> list[SockAddr]:
        if host not in answers:
            raise socket.gaierror(f"{host} not found")
        return answers[host]

    return lookup


def test_a_name_that_resolves_to_a_private_address_is_refused() -> None:
    guard = ConnectionGuard(lookup=lookup_of({"imap.provider.test": [("10.0.0.5", 993)]}))
    with pytest.raises(EndpointError, match="non-public"):
        guard.addresses("imap", IMAP)


def test_one_private_address_among_public_ones_is_enough_to_refuse() -> None:
    guard = ConnectionGuard(lookup=lookup_of({"imap.provider.test": [("8.8.8.8", 993), ("::ffff:192.168.0.1", 993)]}))
    with pytest.raises(EndpointError):
        guard.addresses("imap", IMAP)


def test_public_addresses_pass_and_the_override_allows_private_ones() -> None:
    public = ConnectionGuard(lookup=lookup_of({"imap.provider.test": [("8.8.8.8", 993)]}))
    assert public.addresses("imap", IMAP) == [("8.8.8.8", 993)]
    private = ConnectionGuard(allow_private=True, lookup=lookup_of({"imap.provider.test": [("127.0.0.1", 1993)]}))
    assert private.addresses("imap", IMAP) == [("127.0.0.1", 1993)]


def test_an_unknown_name_is_temporary_not_a_refusal() -> None:
    guard = ConnectionGuard(lookup=lookup_of({}))
    with pytest.raises(MailServerUnavailable, match="cannot be found"):
        guard.addresses("imap", IMAP)


@pytest.mark.parametrize(
    ("kind", "endpoint"),
    [
        ("imap", Endpoint("imap.provider.test", 143, "none")),
        ("imap", Endpoint("imap.provider.test", 993, "starttls")),
        ("imap", Endpoint("imap.provider.test", 465, "ssl")),
        ("smtp", Endpoint("smtp.provider.test", 25, "starttls")),
        ("smtp", Endpoint("smtp.provider.test", 2525, "ssl")),
        ("smtp", Endpoint("smtp.provider.test", 587, "ssl")),
        ("imap", Endpoint("10.0.0.1", 993, "ssl")),
    ],
)
def test_only_encrypted_connections_on_the_standard_ports(kind: str, endpoint: Endpoint) -> None:
    guard = ConnectionGuard(allow_private=True, lookup=lookup_of({endpoint.host: [("127.0.0.1", endpoint.port)]}))
    with pytest.raises(EndpointError):
        guard.addresses(kind, endpoint)  # type: ignore[arg-type]


def test_server_settings_the_connector_accepts() -> None:
    assert remote_endpoint("imap", " IMAP.Example.com. ", 143) == Endpoint("imap.example.com", 143, "starttls")
    assert remote_endpoint("smtp", "smtp.example.com", 465) == Endpoint("smtp.example.com", 465, "ssl")
    for host in ("10.0.0.1", "[::1]", "::1", "localhost", "imap..example.com", "-imap.example.com", "imap.example.123"):
        with pytest.raises(EndpointError):
            remote_endpoint("imap", host, 993)
    with pytest.raises(EndpointError, match="only encrypted"):
        remote_endpoint("smtp", "smtp.example.com", 25)
    assert is_host_name("mail.example.co.uk") and not is_host_name("example")


def test_the_connection_goes_to_the_checked_address() -> None:
    """The name is looked up once; the socket connects to that answer (here a listener on loopback)."""
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    lookups: list[str] = []

    def lookup(host: str, wanted: int) -> list[SockAddr]:
        lookups.append(host)
        return [("127.0.0.1", port)]

    guard = ConnectionGuard(allow_private=True, lookup=lookup)
    with listener, guard.connect("imap", IMAP, 5) as sock:
        assert sock.getpeername() == ("127.0.0.1", port)
    assert lookups == ["imap.provider.test"]


def test_certificates_are_verified_for_the_servers_name(sandbox: Path) -> None:
    """The sandbox's Dovecot has a self-signed certificate for another name: with verification on, no session."""
    guard = ConnectionGuard(allow_private=True, lookup=lookup_of({"imap.provider.test": [("127.0.0.1", 1993)]}))
    with pytest.raises(MailServerUnavailable, match="TLS"):
        RemoteConnector(guard, tls_verify=True).imap(IMAP, 10)
    # The test override only: the same server without verification answers.
    client = RemoteConnector(guard, tls_verify=False).imap(IMAP, 10)
    assert client.has_capability("IMAP4REV1")
    client.logout()
