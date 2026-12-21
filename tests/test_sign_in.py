"""A server that drops the connection during sign-in gets one more try on a new connection; a refusal gets none."""

import io
import socket
import ssl
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from imap_mail_mcp.access import OwnMailboxOnly
from imap_mail_mcp.accounts import Accounts
from imap_mail_mcp.compose import smtp_sign_in
from imap_mail_mcp.config import Endpoint, LocalSettings
from imap_mail_mcp.crypto import SecretBox
from imap_mail_mcp.mail import MailServer, MailServerUnavailable, close_quietly
from imap_mail_mcp.net import ConnectionGuard, MailboxLogin, RemoteConnector, SockAddr
from imap_mail_mcp.remote import LoginRefused, RemoteMailboxes, RemoteMailServer
from imap_mail_mcp.store import Store

IMAP = Endpoint("imap.provider.test", 993, "ssl")
SMTP = Endpoint("smtp.provider.test", 465, "ssl")


class FakeMailServer:
    """IMAP or SMTP on loopback: closes the connection on the first `drops` sign-ins, or refuses every one."""

    def __init__(self, kind: Literal["imap", "smtp"], *, drops: int, tls: ssl.SSLContext | None, refuse: bool = False):
        self.kind = kind
        self.connections = 0
        self.signed_in = 0
        self._drops = drops
        self._refuse = refuse
        self._tls = tls
        self._lock = threading.Lock()
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self) -> None:
        self._listener.close()

    def _serve(self) -> None:
        while True:
            try:
                sock, _ = self._listener.accept()
            except OSError:
                return
            with self._lock:
                self.connections += 1
            threading.Thread(target=self._talk, args=(sock,), daemon=True).start()

    def _talk(self, sock: socket.socket) -> None:
        try:
            if self._tls is not None:
                sock = self._tls.wrap_socket(sock, server_side=True)
            with sock, sock.makefile("rwb") as stream:
                (self._imap if self.kind == "imap" else self._smtp)(stream)
        except OSError:
            pass

    def _drop(self) -> bool:
        with self._lock:
            if self._drops > 0:
                self._drops -= 1
                return True
            self.signed_in += 1
            return False

    def _imap(self, stream: io.BufferedIOBase) -> None:
        _say(stream, b"* OK ready")
        for line in stream:
            tag, command = (line.split() + [b""])[:2]
            match command.upper():
                case b"CAPABILITY":
                    _say(stream, b"* CAPABILITY IMAP4rev1", tag + b" OK done")
                case b"LOGIN" if self._refuse:
                    _say(stream, tag + b" NO [AUTHENTICATIONFAILED] Invalid credentials")
                case b"LOGIN":
                    if self._drop():
                        return
                    _say(stream, tag + b" OK signed in")
                case b"LOGOUT":
                    _say(stream, b"* BYE", tag + b" OK bye")
                    return
                case _:
                    _say(stream, tag + b" BAD unknown")

    def _smtp(self, stream: io.BufferedIOBase) -> None:
        _say(stream, b"220 smtp.provider.test ESMTP")
        for line in stream:
            match line[:4].upper():
                case b"EHLO":
                    _say(stream, b"250-smtp.provider.test", b"250 AUTH PLAIN")
                case b"AUTH":
                    if self._drop():
                        return
                    _say(stream, b"235 2.7.0 signed in")
                case b"QUIT":
                    _say(stream, b"221 bye")
                    return
                case _:
                    _say(stream, b"502 unknown")


def _say(stream: io.BufferedIOBase, *lines: bytes) -> None:
    stream.write(b"".join(line + b"\r\n" for line in lines))
    stream.flush()


@pytest.fixture(scope="module")
def server_tls(tmp_path_factory: pytest.TempPathFactory) -> ssl.SSLContext:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "provider.test")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .sign(key, hashes.SHA256())
    )
    folder = tmp_path_factory.mktemp("tls")
    (folder / "cert.pem").write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    (folder / "key.pem").write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "cert.pem", folder / "key.pem")
    return context


@pytest.fixture
def servers() -> Iterator[list[FakeMailServer]]:
    started: list[FakeMailServer] = []
    yield started
    for server in started:
        server.close()


def connector_to(server: FakeMailServer) -> RemoteConnector:
    def lookup(host: str, wanted: int) -> list[SockAddr]:
        return [("127.0.0.1", server.port)]

    return RemoteConnector(ConnectionGuard(allow_private=True, lookup=lookup), tls_verify=False)


def remote_server(server: FakeMailServer, tmp: Path) -> RemoteMailServer:
    store = Store(tmp / "state.sqlite3")
    accounts = Accounts(store, SecretBox("x" * 32), None, OwnMailboxOnly(), None)
    return RemoteMailServer(RemoteMailboxes(store, accounts), accounts, connector_to(server))


LOGIN = MailboxLogin("anna@example.com", "anna@example.com", IMAP, SMTP)


def start(servers: list[FakeMailServer], server: FakeMailServer) -> FakeMailServer:
    servers.append(server)
    return server


def test_a_sign_in_the_server_dropped_is_tried_once_more(
    servers: list[FakeMailServer], server_tls: ssl.SSLContext, tmp_path: Path
) -> None:
    server = start(servers, FakeMailServer("imap", drops=1, tls=server_tls))
    client = remote_server(server, tmp_path).login(LOGIN, "secret")
    close_quietly(client)
    assert (server.connections, server.signed_in) == (2, 1)


def test_a_server_that_drops_every_sign_in_is_reported_after_one_more_try(
    servers: list[FakeMailServer], server_tls: ssl.SSLContext, tmp_path: Path
) -> None:
    server = start(servers, FakeMailServer("imap", drops=5, tls=server_tls))
    with pytest.raises(MailServerUnavailable, match="imap.provider.test broke during sign-in"):
        remote_server(server, tmp_path).login(LOGIN, "secret")
    assert (server.connections, server.signed_in) == (2, 0)


def test_a_refused_password_is_not_tried_again(
    servers: list[FakeMailServer], server_tls: ssl.SSLContext, tmp_path: Path
) -> None:
    server = start(servers, FakeMailServer("imap", drops=0, tls=server_tls, refuse=True))
    with pytest.raises(LoginRefused) as refused:
        remote_server(server, tmp_path).login(LOGIN, "wrong")
    assert refused.value.code == "AUTHENTICATIONFAILED"
    assert server.connections == 1


def test_local_mode_reports_dropped_sign_ins_as_the_server_not_as_a_wrong_password(
    servers: list[FakeMailServer], tmp_path: Path
) -> None:
    def mail_server(server: FakeMailServer) -> MailServer:
        local = LocalSettings(
            domain=None,
            imap=Endpoint("127.0.0.1", server.port, "none"),
            smtp=Endpoint("127.0.0.1", 1, "ssl"),
            master_user="imap-mail-mcp",
            master_password="master",
            access_file=tmp_path / "access.toml",
            mailbox_db=None,
        )
        return MailServer(local, tls_verify=False)

    once = start(servers, FakeMailServer("imap", drops=1, tls=None))
    assert mail_server(once).verify_password("anna@example.com", "secret") is True
    always = start(servers, FakeMailServer("imap", drops=5, tls=None))
    with pytest.raises(MailServerUnavailable, match="broke during sign-in"):
        mail_server(always).verify_password("anna@example.com", "secret")
    assert always.connections == 2


def test_an_smtp_sign_in_the_server_dropped_is_tried_once_more(
    servers: list[FakeMailServer], server_tls: ssl.SSLContext
) -> None:
    server = start(servers, FakeMailServer("smtp", drops=1, tls=server_tls))
    connector = connector_to(server)
    client = smtp_sign_in(lambda: connector.smtp(SMTP, 10), "anna@example.com", "secret", SMTP.host)
    client.quit()
    assert (server.connections, server.signed_in) == (2, 1)
