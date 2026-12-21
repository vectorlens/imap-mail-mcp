"""Team edition of IMAP Mail MCP: other mailboxes than one's own, groups and "*", with an administrator's approval;
files from the person's computer or the chat attached to messages.

Everything in this folder is under the IMAP Mail MCP Commercial License (LICENSE here), not the AGPL: using it with
real mailboxes needs a license key from VECTORLENS.
"""

import logging
import time
from collections.abc import Iterable
from dataclasses import replace

from imap_mail_mcp.access import Policy, parse_own
from imap_mail_mcp.edition import COMMUNITY, Edition
from imap_mail_mcp.ee.access import parse as parse_team
from imap_mail_mcp.ee.approval import Approvals
from imap_mail_mcp.ee.license import PUBLIC_KEYS, License, LicenseError, verify
from imap_mail_mcp.ee.uploads import Uploads
from imap_mail_mcp.files import FileUploads, UploadDeps

log = logging.getLogger(__name__)

SOON = 30 * 24 * 3600
OWN_ONLY = "community edition, every account opens only its own mailbox"


def _summary(license: License, now: float) -> str:
    if license.expires is None:
        return f"Team edition: licensed to {license.licensee}, no end date."
    summary = f"Team edition: licensed to {license.licensee}, valid until {license.expires.isoformat()}."
    until = license.valid_until
    if until is not None and until - now < SOON:
        summary += f" Expires in {max(0, int((until - now) // 86400))} days."
    return summary


def team_edition(key: str, public_keys: Iterable[bytes] = PUBLIC_KEYS) -> Edition:
    try:
        license = verify(key, public_keys)
    except LicenseError as error:
        log.error("license key refused (%s); running the community edition", error)
        return replace(COMMUNITY, summary=f"License key refused ({error}): {OWN_ONLY}.")
    now = time.time()
    if not license.valid_at(now):
        assert license.expires is not None
        log.error("license of %s expired on %s; running the community edition", license.licensee, license.expires)
        return replace(
            COMMUNITY,
            summary=f"Team license for {license.licensee} expired on {license.expires.isoformat()}: {OWN_ONLY}.",
        )

    def parse_access(text: str, default_domain: str | None, existing: frozenset[str] | None = None) -> Policy:
        if license.valid_at(time.time()):
            return parse_team(text, default_domain, existing)
        return parse_own(text, default_domain, existing)

    def uploads(deps: UploadDeps) -> FileUploads:
        return Uploads(deps, license.valid_at)

    return Edition(
        name="team",
        parse_access=parse_access,
        approvals=Approvals,
        summary=_summary(license, now),
        valid_until=license.valid_until,
        uploads=uploads,
    )
