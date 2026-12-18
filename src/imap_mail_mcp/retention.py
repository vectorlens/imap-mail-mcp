"""Remote mode: how long the hosted service keeps what it stores (the privacy policy at /privacy states the same).

- A message waiting to be sent, and the change text quoting it, leave its preview once it is sent or the preview
  expires (one hour); the preview's summary keeps the sender, recipients, subject and attachment names, not the text.
- Previews, the audit log of tool calls and closed connections (with their tokens) are deleted after AUDIT_DAYS.
- Reports sent with mail_send_feedback are deleted after FEEDBACK_DAYS.

Runs in the background every few minutes, so the actual deletion can come that much later.
"""

import time
from dataclasses import dataclass

from imap_mail_mcp.service import TEXT_LINE
from imap_mail_mcp.store import Store

AUDIT_DAYS = 30
FEEDBACK_DAYS = 365
DAY = 86400.0


@dataclass(frozen=True)
class Pruned:
    previews: int
    tool_calls: int
    connections: int
    reports: int


def prune(store: Store, now: float | None = None) -> Pruned:
    now = time.time() if now is None else now
    audit_cutoff = now - AUDIT_DAYS * DAY
    with store.transaction() as db:
        done = "(result is not null or expires_at < ?)"
        db.execute(
            f"update proposals set payload = json_remove(payload, '$.raw'), change = null where {done}"
            " and (json_extract(payload, '$.raw') is not null or change is not null)",
            (now,),
        )
        db.execute(
            f"update proposals set summary = substr(summary, 1, instr(summary, ?) - 1) where {done}"
            " and kind = 'send' and instr(summary, ?) > 0",
            (TEXT_LINE, now, TEXT_LINE),
        )
        previews = db.execute("delete from proposals where created_at < ?", (audit_cutoff,)).rowcount
        tool_calls = db.execute("delete from tool_calls where at < ?", (audit_cutoff,)).rowcount
        closed = "select id from grants where revoked_at is not null and revoked_at < ?"
        db.execute(f"delete from oauth_tokens where grant_id in ({closed})", (audit_cutoff,))
        db.execute(f"delete from oauth_codes where grant_id in ({closed})", (audit_cutoff,))
        connections = db.execute(
            "delete from grants where revoked_at is not null and revoked_at < ?", (audit_cutoff,)
        ).rowcount
        db.execute("delete from oauth_tokens where expires_at < ?", (audit_cutoff,))
        reports = db.execute("delete from feedback where created_at < ?", (now - FEEDBACK_DAYS * DAY,)).rowcount
    return Pruned(previews, tool_calls, connections, reports)
