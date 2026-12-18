import pytest

from tests.conftest import Harness, structured

pytestmark = pytest.mark.anyio


async def test_connect_and_search(harness: Harness) -> None:
    token = await harness.connect("zoe.adams")
    listed = structured(await harness.call(token, "mail_list_mailboxes"))
    assert len(listed["mailboxes"]) == 24
    found = structured(await harness.call(token, "mail_search", {"subject": "Order WEB/2026/4471"}))
    assert [m["subject"] for m in found["messages"]][:2] == ["Re: Order WEB/2026/4471 – delivery date"] * 2
