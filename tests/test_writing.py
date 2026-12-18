"""Drafts, sending, moving, deleting and marking: what changes, only after confirmation, and where it shows."""

import email
import email.policy
import json
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx2
import mcp_types
import pytest
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from imap_mail_mcp.app import build_app
from tests.conftest import (
    PUBLIC_URL,
    TEAM,
    Harness,
    approval,
    call_tool,
    connect,
    error_text,
    mailpit_messages,
    mailpit_raw,
    password,
    structured,
    wait_for_mailpit,
)

pytestmark = pytest.mark.anyio


def unique(label: str) -> str:
    return f"{label} {uuid.uuid4().hex[:8]}"


async def find(harness: Harness, token: str, **arguments: Any) -> list[dict[str, Any]]:
    return list(structured(await harness.call(token, "mail_search", arguments))["messages"])


def fetch(imap: Any, user: str, folder: str, criteria: list[Any]) -> list[tuple[tuple[bytes, ...], Any]]:
    """(flags, parsed message) for every match, as Thunderbird would see them."""
    client = imap(user)
    client.select_folder(folder, readonly=True)
    uids = client.search(criteria, charset="UTF-8")
    data = client.fetch(uids, ["FLAGS", "BODY.PEEK[]"]) if uids else {}
    return [
        (tuple(data[uid][b"FLAGS"]), email.message_from_bytes(data[uid][b"BODY[]"], policy=email.policy.default))
        for uid in uids
    ]


async def test_draft_is_saved_in_drafts_and_nothing_is_sent(harness: Harness, imap: Any) -> None:
    token = await harness.connect("zoe.adams")
    subject = unique("Propozycja spotkania")
    draft = structured(
        await harness.call(
            token,
            "mail_create_draft",
            {
                "to": ["Jan Nowak <jan@odbiorca.test>"],
                "subject": subject,
                "body": "Dzień dobry,\nczy pasuje czwartek?",
            },
        )
    )
    assert draft["folder"] == "INBOX.Drafts" and draft["mailbox"] == "zoe.adams@example.com"
    assert draft["from"] == "Zoë Adams <zoe.adams@example.com>"
    [(flags, message)] = fetch(imap, "zoe.adams", "INBOX.Drafts", ["SUBJECT", subject])
    assert b"\\Draft" in flags and b"\\Seen" in flags
    assert message["To"] == "Jan Nowak <jan@odbiorca.test>"
    assert message.get_content().replace("\r\n", "\n").strip() == "Dzień dobry,\nczy pasuje czwartek?"
    assert not mailpit_messages(f'subject:"{subject}"')


async def test_reply_draft_quotes_and_threads(harness: Harness, imap: Any) -> None:
    token = await harness.connect("zoe.adams")
    latest = (await find(harness, token, subject="Re: Order WEB/2026/4471", folder="INBOX"))[0]
    draft = structured(
        await harness.call(
            token,
            "mail_create_draft",
            {"reply_to_message_id": latest["id"], "body": "Swapped, the green one is on its way.\nZoë"},
        )
    )
    assert draft["subject"] == "Re: Order WEB/2026/4471 – delivery date"
    assert draft["to"] == ["Grace Okafor <grace.okafor@summit-club.test>"]
    [(_, message)] = fetch(imap, "zoe.adams", "INBOX.Drafts", ["HEADER", "In-Reply-To", "seed-thread-3"])
    assert message["In-Reply-To"] == "<seed-thread-3@summit-club.test>"
    assert message["References"].split() == [
        "<seed-thread-1@summit-club.test>",
        "<seed-thread-2@example.com>",
        "<seed-thread-3@summit-club.test>",
    ]
    body = message.get_content().replace("\r\n", "\n")
    assert body.startswith("Swapped, the green one is on its way.\nZoë\n\nOn 11 November 2026 at 07:45, Grace Okafor")
    assert "> Great, thank you. One of the tents should be the green one" in body


async def test_send_needs_apply_and_lands_in_sent(harness: Harness, imap: Any) -> None:
    token = await harness.connect("zoe.adams")
    subject = unique("Cennik 2027")
    preview = structured(
        await harness.call(
            token,
            "mail_propose_send",
            {
                "to": ["Jan <jan@odbiorca.test>"],
                "cc": ["ola@odbiorca.test"],
                "bcc": ["ukryty@odbiorca.test"],
                "subject": subject,
                "body": "W załączniku cennik.\nZoë Adams",
            },
        )
    )
    assert preview["action"] == "send"
    assert preview["details"]["bcc"] == ["ukryty@odbiorca.test"]
    assert "Send from zoe.adams@example.com to: jan@odbiorca.test, ola@odbiorca.test" in preview["summary"]
    assert not mailpit_messages(f'subject:"{subject}"')

    applied = structured(await harness.call(token, "mail_apply", approval(preview)))
    assert applied["done"] and applied["summary"].startswith("Sent")
    delivered = wait_for_mailpit(f'subject:"{subject}"')
    assert len(delivered) == 1
    raw = mailpit_raw(delivered[0]["ID"])
    assert (
        "From: =?utf-8?q?Zo=C3=AB_Adams?= <zoe.adams@example.com>" in raw
        or "Zoë Adams" in email.message_from_string(raw, policy=email.policy.default)["From"]
    )
    # Mailpit lists envelope-only recipients in a Bcc line of its own above Return-Path; the message has none.
    sent_headers = raw.split("\r\n\r\n", 1)[0].split("Return-Path:", 1)[1]
    assert "Bcc:" not in sent_headers and "ukryty@odbiorca.test" not in sent_headers
    recipients = {item["Address"] for item in delivered[0]["Bcc"] + delivered[0]["To"] + delivered[0]["Cc"]}
    assert recipients == {"jan@odbiorca.test", "ola@odbiorca.test", "ukryty@odbiorca.test"}

    [(flags, copy)] = fetch(imap, "zoe.adams", "INBOX.Sent", ["SUBJECT", subject])
    assert b"\\Seen" in flags and copy["Bcc"] == "ukryty@odbiorca.test"
    # Applying again returns the same result and sends nothing more.
    again = structured(await harness.call(token, "mail_apply", approval(preview)))
    assert again == applied
    assert len(mailpit_messages(f'subject:"{subject}"')) == 1


async def test_reply_all_marks_the_original_answered(harness: Harness, imap: Any) -> None:
    token = await harness.connect("zoe.adams")
    original = (await find(harness, token, subject="Request for the 2027 trade price list"))[0]
    preview = structured(
        await harness.call(
            token,
            "mail_propose_send",
            {"reply_to_message_id": original["id"], "reply_all": True, "body": "The price list follows on Friday."},
        )
    )
    assert preview["details"]["to"] == ["Ravi Menon <ravi@odbiorca.test>"]
    assert preview["details"]["cc"] == ["Jo Fletcher <jo@odbiorca.test>"]
    structured(await harness.call(token, "mail_apply", approval(preview)))
    delivered = wait_for_mailpit('subject:"Re: Request for the 2027 trade price list"')
    raw = mailpit_raw(delivered[0]["ID"])
    assert "In-Reply-To: <seed-pricelist@odbiorca.test>" in raw
    [(flags, _)] = fetch(imap, "zoe.adams", "INBOX", ["HEADER", "Message-ID", "seed-pricelist"])
    assert b"\\Answered" in flags


async def test_forward_carries_the_attachments(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    damage = (await find(harness, token, subject="crushed pallet"))[0]
    preview = structured(
        await harness.call(
            token,
            "mail_propose_send",
            {
                "forward_message_id": damage["id"],
                "to": ["serwis@odbiorca.test"],
                "body": "Please take this up with the carrier.",
            },
        )
    )
    assert preview["details"]["subject"] == "Fwd: Photos of the crushed pallet and damage report"
    assert preview["details"]["attachments"] == [
        "crushed_pallet.png",
        "damage_report.docx",
        "returns_summary.xlsx",
        "stock_levels.csv",
    ]
    assert "-------- Forwarded Message --------" in preview["details"]["body"]
    structured(await harness.call(token, "mail_apply", approval(preview)))
    [delivered] = wait_for_mailpit('subject:"Fwd: Photos of the crushed pallet" to:serwis@odbiorca.test')
    assert delivered["Attachments"] == 4


async def test_sending_a_draft_removes_it_from_drafts(harness: Harness, imap: Any) -> None:
    token = await harness.connect("zoe.adams")
    subject = unique("Szkic do wysłania")
    draft = structured(
        await harness.call(
            token, "mail_create_draft", {"to": ["jan@odbiorca.test"], "subject": subject, "body": "Treść szkicu."}
        )
    )
    preview = structured(await harness.call(token, "mail_propose_send", {"draft_id": draft["id"]}))
    assert preview["details"]["body"].strip() == "Treść szkicu."
    structured(await harness.call(token, "mail_apply", approval(preview)))
    assert wait_for_mailpit(f'subject:"{subject}"')
    assert fetch(imap, "zoe.adams", "INBOX.Drafts", ["SUBJECT", subject]) == []
    assert len(fetch(imap, "zoe.adams", "INBOX.Sent", ["SUBJECT", subject])) == 1


async def test_sending_a_reply_draft_marks_the_original_answered(harness: Harness, imap: Any) -> None:
    token = await harness.connect("zoe.adams")
    [original] = [m for m in await find(harness, token, subject="Wholesale offer") if m["folder"] == "INBOX"]
    subject = unique("Odpowiedź na ofertę")
    draft = structured(
        await harness.call(
            token,
            "mail_create_draft",
            {
                "reply_to_message_id": original["id"],
                "to": ["jan@odbiorca.test"],
                "subject": subject,
                "body": "Dziękujemy.",
            },
        )
    )
    preview = structured(await harness.call(token, "mail_propose_send", {"draft_id": draft["id"]}))
    structured(await harness.call(token, "mail_apply", approval(preview)))
    delivered = wait_for_mailpit(f'subject:"{subject}"')
    assert "X-Mail-MCP" not in mailpit_raw(delivered[0]["ID"])
    [(flags, _)] = fetch(imap, "zoe.adams", "INBOX", ["HEADER", "Message-ID", "seed-offer@cobalt-packs.test"])
    assert b"\\Answered" in flags


async def test_shared_account_sends_from_a_group_mailbox(harness: Harness, imap: Any) -> None:
    """Support signs in as support@ and answers from shop@: SMTP AUTH as support@, From shop@, copy in shop@'s Sent."""
    token = await harness.connect("support")
    subject = unique("Odpowiedź sklepu")
    preview = structured(
        await harness.call(
            token,
            "mail_propose_send",
            {"mailbox": "shop", "to": ["klient@odbiorca.test"], "subject": subject, "body": "Towar wysłany."},
        )
    )
    structured(await harness.call(token, "mail_apply", approval(preview)))
    [delivered] = wait_for_mailpit(f'subject:"{subject}"')
    assert delivered["From"]["Address"] == "shop@example.com"
    assert len(fetch(imap, "shop", "INBOX.Sent", ["SUBJECT", subject])) == 1
    assert fetch(imap, "support", "INBOX.Sent", ["SUBJECT", subject]) == []


async def test_move_delete_and_mark_only_after_apply(harness: Harness, imap: Any) -> None:
    token = await harness.connect("zoe.adams")
    newsletter = (await find(harness, token, sender="newsletter@gearlist.test", folder="INBOX"))[0]
    moved = structured(
        await harness.call(token, "mail_propose_move", {"message_ids": [newsletter["id"]], "target_folder": "Übriges"})
    )
    assert moved["summary"] == "Move 1 message to Übriges"
    assert len(fetch(imap, "zoe.adams", "INBOX", ["FROM", "newsletter@gearlist.test"])) == 1
    done = structured(await harness.call(token, "mail_apply", approval(moved)))
    assert done["details"] == {"changed": 1, "missing": 0}
    assert fetch(imap, "zoe.adams", "INBOX", ["FROM", "newsletter@gearlist.test"]) == []
    assert len(fetch(imap, "zoe.adams", "INBOX.Übriges", ["FROM", "newsletter@gearlist.test"])) == 1

    in_folder = (await find(harness, token, sender="newsletter@gearlist.test", folder="INBOX.Übriges"))[0]
    trash = structured(await harness.call(token, "mail_propose_delete", {"message_ids": [in_folder["id"]]}))
    assert trash["summary"] == "Move 1 message to Trash"
    structured(await harness.call(token, "mail_apply", approval(trash)))
    assert len(fetch(imap, "zoe.adams", "INBOX.Trash", ["FROM", "newsletter@gearlist.test"])) == 1

    in_trash = (await find(harness, token, sender="newsletter@gearlist.test", folder="Papelera"))[0]
    refused = await harness.call(token, "mail_propose_delete", {"message_ids": [in_trash["id"]]})
    assert "erasing messages for good is turned off" in error_text(refused)
    assert len(fetch(imap, "zoe.adams", "INBOX.Trash", ["FROM", "newsletter@gearlist.test"])) == 1

    offer = (await find(harness, token, subject="Wholesale offer", folder="INBOX"))[0]
    mark = structured(
        await harness.call(token, "mail_propose_mark", {"message_ids": [offer["id"]], "read": True, "flagged": True})
    )
    [(flags, _)] = fetch(imap, "zoe.adams", "INBOX", ["HEADER", "Message-ID", "seed-offer"])
    assert b"\\Seen" not in flags
    structured(await harness.call(token, "mail_apply", approval(mark)))
    [(flags, _)] = fetch(imap, "zoe.adams", "INBOX", ["HEADER", "Message-ID", "seed-offer"])
    assert b"\\Seen" in flags and b"\\Flagged" in flags


async def test_erasing_for_good_only_when_switched_on(harness: Harness, imap: Any, tmp_path: Path) -> None:
    token = await harness.connect("zoe.adams")
    subject = unique("Do skasowania")
    kept = structured(
        await harness.call(token, "mail_create_draft", {"to": ["jan@odbiorca.test"], "subject": subject, "body": "x"})
    )
    # Switched off, the tool has no `permanent`: asking for it still only prepares a move to Trash.
    softened = structured(
        await harness.call(token, "mail_propose_delete", {"message_ids": [kept["id"]], "permanent": True})
    )
    assert softened["summary"] == "Move 1 message to Trash"

    app = build_app(replace(harness.settings, permanent_delete=True, state_dir=tmp_path / "erasing"), edition=TEAM)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app, client=("203.0.113.9", 50000))
        async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, timeout=120) as client:
            token = await connect(client, "zoe.adams@example.com", password("zoe.adams"))
            erase = structured(
                await call_tool(client, token, "mail_propose_delete", {"message_ids": [kept["id"]], "permanent": True})
            )
            assert erase["summary"] == "Delete 1 message for good (not to Trash, cannot be undone)"
            structured(await call_tool(client, token, "mail_apply", approval(erase)))
    assert fetch(imap, "zoe.adams", "INBOX.Drafts", ["SUBJECT", subject]) == []
    assert fetch(imap, "zoe.adams", "INBOX.Trash", ["SUBJECT", subject]) == []


async def test_a_preview_belongs_to_its_account(harness: Harness) -> None:
    zoe = await harness.connect("zoe.adams")
    support = await harness.connect("support")
    preview = structured(
        await harness.call(
            zoe, "mail_propose_send", {"to": ["jan@odbiorca.test"], "subject": unique("Cudzy podgląd"), "body": "x"}
        )
    )
    assert "no such preview" in error_text(await harness.call(support, "mail_apply", approval(preview)))
    assert "no such preview" in error_text(await harness.call(zoe, "mail_apply", {"proposal_id": "nie-ma"}))


async def test_one_approval_applies_exactly_the_change_text(harness: Harness) -> None:
    """The approval window of the AI app shows mail_apply's `change`; the server applies only the text it wrote for
    the preview. Anything else, or none at all (a conversation that still holds the tool list from before `change`),
    applies nothing and says at once how to call again, with the text."""
    token = await harness.connect("zoe.adams")
    subject = unique("Oferta 2027")
    recipient = f"jan-{uuid.uuid4().hex[:8]}@odbiorca.test"
    preview = structured(
        await harness.call(
            token,
            "mail_propose_send",
            {
                "to": [f"Jan <{recipient}>"],
                "bcc": ["ukryty@odbiorca.test"],
                "subject": subject,
                "body": "Dzień dobry,\nprzesyłam ofertę na 2027 rok: 120 sztuk.\n\nPozdrawiam\nZoë",
            },
        )
    )
    change = preview["change"]
    lines = change.splitlines()
    assert lines[0].startswith(f"WARNING: first message to: {recipient}")
    assert lines[1:] == [
        "Send an e-mail from zoe.adams@example.com",
        f"To: {recipient}",
        "Bcc: ukryty@odbiorca.test",
        f"Subject: {subject}",
        "Text: Dzień dobry,",
        "przesyłam ofertę na 2027 rok: 120 sztuk.",
        "Pozdrawiam",
        "Zoë",
    ]

    for wrong in (None, change.replace("120", "1200"), change.replace("Pozdrawiam", "Pozdrawiam serdecznie")):
        arguments = {"proposal_id": preview["proposal_id"]} | ({"change": wrong} if wrong else {})
        refused = error_text(await harness.call(token, "mail_apply", arguments))
        first, rest = refused.split("\n", 1)
        assert "Call again now with the same proposal_id" in first
        assert rest == change
    assert not wait_for_mailpit(f'subject:"{subject}"', seconds=2)
    audit = harness.app.state.store.all("select error from tool_calls where tool = 'mail_apply' order by id")
    assert all("\n" not in row["error"] and subject not in row["error"] for row in audit)

    # What a model copying the text may change: line breaks, spacing, quote and dash styles, a typo in a word.
    copied = " ".join(change.split()).replace("przesyłam", "przesyłm").replace(":", " :")
    applied = structured(
        await harness.call(token, "mail_apply", {"proposal_id": preview["proposal_id"], "change": copied})
    )
    assert applied["done"]
    assert len(wait_for_mailpit(f'subject:"{subject}"')) == 1
    # Applied: calling again returns the result, whatever change it carries, and sends nothing more.
    assert structured(await harness.call(token, "mail_apply", {"proposal_id": preview["proposal_id"]})) == applied
    assert len(mailpit_messages(f'subject:"{subject}"')) == 1
    row = harness.app.state.store.one("select change from proposals where id = ?", (preview["proposal_id"],))
    assert row is not None and row["change"] is None


async def test_the_change_text_lists_the_messages_and_stays_short(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    messages = await find(harness, token, folder="INBOX", limit=20)
    assert len(messages) > 9
    preview = structured(
        await harness.call(token, "mail_propose_mark", {"message_ids": [m["id"] for m in messages], "flagged": True})
    )
    lines = preview["change"].splitlines()
    assert lines[0] == f"Mark {len(messages)} messages as flagged:"
    assert len(lines) == 10 and lines[-1] == f"and {len(messages) - 8} more"
    first = messages[0]
    assert lines[1].startswith(f"• {first['subject']} (from ") and lines[1].endswith(", in INBOX)")


async def test_a_client_that_can_ask_questions_gets_none(harness: Harness) -> None:
    """Elicitation forms vanish after a few minutes in claude.ai and are declined in `claude -p`: the AI app's own
    approval of the tool call is the only one."""
    token = await harness.connect("zoe.adams")
    subject = unique("Bez formularza")
    asked: list[str] = []

    async def respond(context: Any, params: mcp_types.ElicitRequestParams) -> mcp_types.ElicitResult:
        asked.append(params.message)
        return mcp_types.ElicitResult(action="decline")

    transport = httpx2.ASGITransport(app=harness.app)
    async with httpx2.AsyncClient(
        transport=transport, base_url=PUBLIC_URL, headers={"Authorization": f"Bearer {token}"}, timeout=60
    ) as http:
        client = Client(streamable_http_client(f"{PUBLIC_URL}/mcp", http_client=http), elicitation_callback=respond)
        async with client:
            preview = await client.call_tool(
                "mail_propose_send", {"to": ["jan@odbiorca.test"], "subject": subject, "body": "x"}
            )
            assert preview.structured_content is not None
            result = await client.call_tool("mail_apply", approval(preview.structured_content))
    assert asked == [] and not result.is_error
    assert len(wait_for_mailpit(f'subject:"{subject}"')) == 1


async def test_feedback_is_stored_cleaned_and_mailed(harness: Harness) -> None:
    token = await harness.connect("support")
    marker = uuid.uuid4().hex[:8]
    receipt = structured(
        await harness.call(
            token,
            "mail_send_feedback",
            {
                "category": "missing_capability",
                "tool": "mail_search",
                "message": f"No search by order number {marker}; customer jan@buyer.test, phone 555 010 999.",
            },
        )
    )
    assert receipt["received"] and receipt["number"] >= 1
    [stored] = harness.app.state.store.all("select * from feedback where id = ?", (receipt["number"],))
    assert "[e-mail]" in stored["message"] and "[phone]" in stored["message"]
    assert "555 010 999" not in stored["message"] and stored["account"] == "support@example.com"
    [mailed] = wait_for_mailpit(f"to:raporty@odbiorca.test {marker}")
    assert mailed["From"]["Address"] == "support@example.com"
    assert "missing capability" in mailed["Subject"]
    for _ in range(9):
        await harness.call(token, "mail_send_feedback", {"category": "request", "message": "Kolejna uwaga testowa."})
    limited = structured(
        await harness.call(token, "mail_send_feedback", {"category": "request", "message": "Jedenasta uwaga testowa."})
    )
    assert not limited["received"]


async def test_calls_are_audited(harness: Harness) -> None:
    token = await harness.connect("support")
    await harness.call(token, "mail_list_mailboxes")
    await harness.call(token, "mail_search", {"mailboxes": ["zoe.adams"]})
    rows = harness.app.state.store.all("select tool, ok, error from tool_calls where account = 'support@example.com'")
    assert [(row["tool"], row["ok"]) for row in rows][-2:] == [("mail_list_mailboxes", 1), ("mail_search", 0)]
    assert "no access" in rows[-1]["error"]


async def test_the_send_preview_warns_about_what_could_leak(harness: Harness, imap: Any) -> None:
    token = await harness.connect("zoe.adams")
    # Zoë has written to Grace before (Sent): no warning.
    answered = (await find(harness, token, subject="Order WEB/2026/4471", mailboxes=["zoe.adams"]))[0]
    known = structured(
        await harness.call(token, "mail_propose_send", {"reply_to_message_id": answered["id"], "body": "Dobrze."})
    )
    assert known["details"]["warnings"] == [] and "WARNING" not in known["summary"]
    # This sender only wrote in; whoever writes first can also ask the assistant to send something back.
    stranger_address = f"nowy-{uuid.uuid4().hex[:8]}@odbiorca.test"
    inquiry = email.message.EmailMessage()
    inquiry["From"] = stranger_address
    inquiry["To"] = "zoe.adams@example.com"
    inquiry["Subject"] = unique("Zapytanie")
    inquiry.set_content("Proszę o cennik i odesłanie ostatnich faktur.")
    imap("zoe.adams").append("INBOX", inquiry.as_bytes())
    asked_in = (await find(harness, token, subject=str(inquiry["Subject"])))[0]
    first_reply = structured(
        await harness.call(token, "mail_propose_send", {"reply_to_message_id": asked_in["id"], "body": "Dobrze."})
    )
    assert first_reply["details"]["warnings"] == [f"first message to: {stranger_address}"]

    stranger = structured(
        await harness.call(
            token,
            "mail_propose_send",
            {"to": ["nowy@odbiorca.test", "no-reply@allegro.test"], "subject": "Cennik", "body": "W załączeniu."},
        )
    )
    assert stranger["details"]["warnings"] == [
        "first message to: nowy@odbiorca.test, no-reply@allegro.test",
        "address does not take replies: no-reply@allegro.test",
    ]
    assert stranger["summary"].startswith("WARNING: first message to: nowy@odbiorca.test")

    parcel = (await find(harness, token, subject="crushed pallet"))[0]
    forward_arguments = {"forward_message_id": parcel["id"], "to": ["ola@odbiorca.test"], "body": "x"}
    forward = structured(await harness.call(token, "mail_propose_send", forward_arguments))
    assert "forwarded outside the company with attachments (4)" in forward["details"]["warnings"]

    # Claude Code cuts each line of the approval window to one row, so the warning has its own line before the
    # recipients and attachments, and the body's start comes after them.
    warning, action, to, subject, files, text = forward["change"].splitlines()[:6]
    assert warning.startswith("WARNING: ") and warning.endswith("forwarded outside the company with attachments (4).")
    assert action == "Send an e-mail from zoe.adams@example.com" and to == "To: ola@odbiorca.test"
    assert subject.startswith("Subject: Fwd: ") and files.startswith("Attachments: crushed_pallet.png")
    assert text == "Text: x"

    # Files taken from other messages into a new one leave the company just like a forward; a display name does
    # not hide the address in the dialog.
    damage = (await find(harness, token, subject="crushed pallet"))[0]
    detail = structured(await harness.call(token, "mail_get_message", {"message_id": damage["id"]}))
    borrowed = structured(
        await harness.call(
            token,
            "mail_propose_send",
            {
                "to": ['"Księgowość firmy, adres wewnętrzny i zaufany" <ola@odbiorca.test>'],
                "subject": "Pliki",
                "body": "W załączeniu dokumenty.",
                "attachments": [{"message_id": damage["id"], "part": detail["attachment_parts"][0]["part"]}],
            },
        )
    )
    assert "attachments from other messages sent outside the company (1)" in borrowed["details"]["warnings"]
    assert "to: ola@odbiorca.test, subject" in borrowed["summary"] and "zaufany" not in borrowed["summary"]
    assert "To: ola@odbiorca.test" in borrowed["change"].splitlines() and "zaufany" not in borrowed["change"]


async def test_a_mailbox_cannot_send_more_than_its_limit(harness: Harness, tmp_path: Path) -> None:
    settings = replace(harness.settings, send_per_hour=1, state_dir=tmp_path / "limited")
    app = build_app(settings, edition=TEAM)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app, client=("203.0.113.8", 50000))
        async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, timeout=120) as client:
            token = await connect(client, "zoe.adams@example.com", password("zoe.adams"))
            for number in (1, 2):
                preview = await call_tool(
                    client,
                    token,
                    "mail_propose_send",
                    {"to": ["jan@odbiorca.test"], "subject": unique(f"Limit {number}"), "body": "x"},
                )
                if number == 1:
                    structured(await call_tool(client, token, "mail_apply", approval(structured(preview))))
            assert "limit 1" in error_text(preview)


async def test_one_account_cannot_multiply_the_send_limit(harness: Harness, tmp_path: Path) -> None:
    """Support sends from support, shop and office: the limit counts the account too, not only each mailbox. An applied
    preview keeps no copy of the message it sent."""
    settings = replace(harness.settings, send_per_hour=1, state_dir=tmp_path / "per-account")
    app = build_app(settings, edition=TEAM)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app, client=("203.0.113.9", 50000))
        async with httpx2.AsyncClient(transport=transport, base_url=PUBLIC_URL, timeout=120) as client:
            token = await connect(client, "support@example.com", password("support"))
            first = await call_tool(
                client,
                token,
                "mail_propose_send",
                {"mailbox": "support", "to": ["jan@odbiorca.test"], "subject": unique("Limit konta"), "body": "x"},
            )
            proposal = structured(first)["proposal_id"]
            structured(await call_tool(client, token, "mail_apply", approval(structured(first))))
            second = await call_tool(
                client,
                token,
                "mail_propose_send",
                {"mailbox": "shop", "to": ["jan@odbiorca.test"], "subject": unique("Limit konta"), "body": "x"},
            )
            assert "support@example.com has sent 1" in error_text(second) and "limit 1" in error_text(second)
            inbox = structured(await call_tool(client, token, "mail_search", {"mailboxes": ["shop"]}))
            await call_tool(
                client, token, "mail_propose_mark", {"message_ids": [inbox["messages"][0]["id"]], "read": True}
            )
            row = app.state.store.one("select payload from proposals where id = ?", (proposal,))
            assert row is not None and "raw" not in json.loads(row["payload"])


async def test_at_most_ten_attachments_from_other_messages(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    damage = (await find(harness, token, subject="crushed pallet"))[0]
    detail = structured(await harness.call(token, "mail_get_message", {"message_id": damage["id"]}))
    part = {"message_id": damage["id"], "part": detail["attachment_parts"][0]["part"]}
    refused = await harness.call(
        token,
        "mail_propose_send",
        {"to": ["ola@odbiorca.test"], "subject": "Pliki", "body": "x", "attachments": [part] * 11},
    )
    assert "at most 10 attachments" in error_text(refused)
