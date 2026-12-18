"""SEARCH commands every IMAP server parses. A large free provider's server refuses (or answers wrongly) an OR
whose operand is a bare OR, and stalls on a literal inside parentheses; the connector must send neither, and still
find the same messages. The strict client below refuses those shapes as that server does, on top of the sandbox's
real Dovecot."""

import imaplib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from imapclient import IMAPClient, literal

from imap_mail_mcp.mail import AnyOf, MailError, MailSession, search_commands, search_term
from imap_mail_mcp.service import _criteria
from tests.conftest import DOMAIN, MASTER_PASSWORD

ARGUMENTS = {"HEADER": 2, **dict.fromkeys(("FROM", "TO", "CC", "BCC", "SUBJECT", "TEXT", "BODY"), 1)}
ARGUMENTS |= dict.fromkeys(("SINCE", "BEFORE", "ON", "UID", "LARGER", "SMALLER", "KEYWORD"), 1)


def _key(items: list[Any], at: int, inside: bool) -> int:
    """Checks one search key starting at `at`; returns where the next one starts."""
    item = items[at]
    if isinstance(item, list):
        _keys(item, inside=True)
        return at + 1
    name = str(item).upper()
    if name == "OR":
        at += 1
        for _ in range(2):
            operand = items[at]
            if not isinstance(operand, list) and str(operand).upper() in ("OR", "NOT"):
                raise imaplib.IMAP4.error("SEARCH failed: Internal error. Try again later...")
            at = _key(items, at, inside)
        return at
    if name == "NOT":
        return _key(items, at + 1, inside)
    count = ARGUMENTS.get(name, 0)
    arguments = items[at + 1 : at + 1 + count]
    if inside and any(isinstance(argument, literal) for argument in arguments):
        raise TimeoutError("the server stalled on a literal inside parentheses")
    return at + 1 + count


def _keys(items: list[Any], inside: bool = False) -> None:
    at = 0
    while at < len(items):
        at = _key(items, at, inside)


class StrictServer(IMAPClient):  # type: ignore[misc]
    def search(self, criteria: Any = "ALL", charset: str | None = None) -> Any:
        _keys(list(criteria))
        return super().search(criteria, charset)

    def sort(self, sort_criteria: Any, criteria: Any = "ALL", charset: str = "UTF-8") -> Any:
        _keys(list(criteria))
        return super().sort(sort_criteria, criteria, charset)


def _open(client_type: type[IMAPClient]) -> IMAPClient:
    client = client_type("127.0.0.1", port=1143, ssl=False)
    client.login(f"zoe.adams@{DOMAIN}*imap-mail-mcp", MASTER_PASSWORD)
    return client


@pytest.fixture
def sessions(sandbox: Path) -> Iterator[tuple[MailSession, MailSession]]:
    strict, plain = _open(StrictServer), _open(IMAPClient)
    yield MailSession(strict, f"zoe.adams@{DOMAIN}"), MailSession(plain, f"zoe.adams@{DOMAIN}")
    strict.logout()
    plain.logout()


def test_the_strict_server_refuses_what_the_provider_refuses() -> None:
    with pytest.raises(imaplib.IMAP4.error):
        _keys(["OR", "OR", "FROM", "a", "SUBJECT", "a", "TO", "a"])
    with pytest.raises(TimeoutError):
        _keys([["FROM", literal(b"a")]])
    _keys(["OR", ["OR", "FROM", "a", "SUBJECT", "a"], "TO", "a"])
    _keys(["OR", "FROM", literal(b"a"), "SUBJECT", literal(b"a")])


def test_searches_find_the_same_on_a_strict_server(sessions: tuple[MailSession, MailSession]) -> None:
    strict, plain = sessions
    cases = {
        "query words": _criteria("Cobalt offer", None, None, None, None, None, None, False, False, False),
        "accented query word": _criteria("nátisku", None, None, None, None, None, None, False, False, False),
        "accented and plain words": _criteria(
            "Kontrola nátisku", None, None, None, None, None, None, False, False, False
        ),
        "recipient": _criteria(None, None, "zoe", None, None, None, None, False, False, False),
        "sender and text": _criteria(None, "mara", None, None, "COBALT-TRADE-27", None, None, False, False, False),
        "symbols": _criteria("(WEB/2026/4471)*", None, None, None, None, None, None, False, False, False),
    }
    found = {}
    for name, criteria in cases.items():
        strict.open("INBOX")
        plain.open("INBOX")
        found[name] = strict.search(criteria, 50)
        assert found[name] == plain.search(criteria, 50), name
    assert found["query words"][1] >= 1 and found["accented query word"][1] == 1
    assert found["accented and plain words"][1] == 1 and found["recipient"][1] >= 3
    assert found["sender and text"][1] == 1 and found["symbols"][1] == 0


def test_a_thread_is_found_on_a_strict_server(sessions: tuple[MailSession, MailSession]) -> None:
    strict, _ = sessions
    ids = ["<seed-thread-1@summit-club.test>", "<seed-thread-2@example.com>", "<unknown@x.test>"]
    inbox = strict.find_by_message_id("INBOX", ids)
    sent = strict.find_by_message_id("INBOX.Sent", ids)
    assert len(inbox) == 2 and len(sent) == 1
    many = [f"<missing-{number}@x.test>" for number in range(57)] + ids
    assert strict.find_by_message_id("INBOX", many) == inbox
    assert strict.has_written_to("grace.okafor@summit-club.test")
    assert not strict.has_written_to("nikt@nigdzie.test")


def test_search_terms_never_become_query_syntax() -> None:
    assert search_term("jan.nowak@example.com") == "jan.nowak@example.com"
    assert search_term("Jan Nowak") == "Jan Nowak"  # imapclient quotes it
    for value in ("nátisku", "a)b", "50%", "x*", "{3}", "line\nbreak"):
        assert isinstance(search_term(value), literal), value


def test_any_of_shapes() -> None:
    plain = AnyOf.of(*(("HEADER", "Message-ID", f"<{n}@x.test>") for n in range(5)))
    [command] = search_commands([plain])
    assert command[0] == "OR" and isinstance(command[1], list) and isinstance(command[-1], list)
    word = search_term("nátisku")
    accented = AnyOf.of(("FROM", word), ("SUBJECT", word), ("TO", word), ("CC", word))
    assert search_commands(["UNSEEN", accented]) == [
        ["UNSEEN", "OR", "FROM", word, "SUBJECT", word],
        ["UNSEEN", "OR", "TO", word, "CC", word],
    ]
    assert search_commands([]) == [["ALL"]]
    with pytest.raises(MailError, match="too many words"):
        search_commands([accented] * 5)
