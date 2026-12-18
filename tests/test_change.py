"""The change text: short enough for an approval window, and checked tolerantly but exactly when applying."""

from imap_mail_mcp.change import CHANGE_LINES, call_again, listing, same_change, with_text

WRITTEN = """Send an e-mail from zoe@example.com
To: jan@example.com
Subject: Oferta „Mgławica” – 2027
Text: Cena 1 200 zł za 12 sztuk."""


def test_what_copying_may_change() -> None:
    assert same_change(WRITTEN, WRITTEN)
    assert same_change(" ".join(WRITTEN.split()), WRITTEN)
    assert same_change(WRITTEN.replace("„Mgławica”", '"Mgławica"').replace("–", "-"), WRITTEN)
    assert same_change(WRITTEN.replace("Mgławica", "Mgężawica"), WRITTEN)
    assert same_change("• " + WRITTEN.replace("\n", "\n- "), WRITTEN)


def test_what_copying_may_not_change() -> None:
    assert not same_change(WRITTEN.replace("1 200", "1 300"), WRITTEN)
    assert not same_change(WRITTEN.replace("12 sztuk", "120 sztuk"), WRITTEN)
    assert not same_change(WRITTEN.replace("jan@example.com", "jan@example.org"), WRITTEN)
    assert not same_change(WRITTEN.replace("Cena", "Cena netto"), WRITTEN)
    assert not same_change(WRITTEN.replace("Oferta", "Faktura"), WRITTEN)
    assert not same_change(WRITTEN[:60], WRITTEN)


def test_long_lists_and_texts_stay_within_the_window() -> None:
    entries = [f"Message {n} (from Anna, in INBOX)" for n in range(25)]
    lines = listing("Move 25 messages to Archive:", entries).splitlines()
    assert len(lines) == CHANGE_LINES and lines[-1] == "and 17 more" and lines[1] == "• Message 0 (from Anna, in INBOX)"
    assert listing("Mark 2 messages as read:", entries[:2]).splitlines()[1:] == [f"• {e}" for e in entries[:2]]

    body = "\n".join(f"Line {n}" for n in range(30))
    text = with_text(["Send an e-mail from a@example.com", "To: b@example.com", "Subject: x"], body).splitlines()
    assert len(text) == CHANGE_LINES and text[3] == "Text: Line 0" and text[-1] == "and 24 more lines of text"
    assert with_text(["Subject: x"], "").splitlines() == ["Subject: x", "Text: (empty)"]
    assert len(with_text(["Subject: x"], "y" * 500).splitlines()[1]) < 200


def test_the_refusal_says_first_what_to_do_then_carries_the_text() -> None:
    first, rest = call_again(WRITTEN).split("\n", 1)
    assert "Call again now with the same proposal_id" in first and rest == WRITTEN
