"""Files the person brings from outside the mailbox to attach to a message: from their computer or phone through an
upload link, or attached to a ChatGPT conversation. The team edition (imap_mail_mcp.ee.uploads) does the work; the
community edition says what it takes."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

import httpx2
from pydantic import BaseModel, ConfigDict, Field
from starlette.routing import BaseRoute

from imap_mail_mcp.compose import Attachment
from imap_mail_mcp.crypto import SecretBox
from imap_mail_mcp.mail import MailError
from imap_mail_mcp.store import Store

NEEDS_TEAM = (
    "Attaching files from the person's computer or from the chat needs the team edition of IMAP Mail (a license "
    "key: https://vectorlens.ai/en/contact/). Meanwhile, attach files from other messages, or save the draft and let "
    "the person add the file in their mail app."
)


class ChatFile(BaseModel):
    """A file attached to a ChatGPT conversation, as ChatGPT passes it to a tool (`openai/fileParams`)."""

    model_config = ConfigDict(extra="forbid")

    download_url: str
    file_id: str
    mime_type: str = ""
    file_name: str = ""


class UploadedFile(BaseModel):
    name: str
    type: str
    size: int


class UploadLink(BaseModel):
    upload_id: str
    url: str
    open_until: str = Field(description="Files can be uploaded through the link until then.")
    files: list[UploadedFile]
    note: str


@dataclass(frozen=True)
class UploadDeps:
    store: Store
    box: SecretBox
    public_url: str
    http: httpx2.AsyncClient


class FileUploads(Protocol):
    def create(self, account: str) -> UploadLink: ...

    def status(self, account: str, upload_id: str) -> UploadLink: ...

    def attachments(self, account: str, upload_id: str) -> list[Attachment]: ...

    async def from_chat(self, files: Sequence[ChatFile]) -> list[Attachment]: ...

    def routes(self) -> list[BaseRoute]: ...

    def prune(self, now: float) -> int:
        """Deletes files whose time is up; returns how many."""
        ...


class NoUploads:
    def create(self, account: str) -> UploadLink:
        raise MailError(NEEDS_TEAM)

    def status(self, account: str, upload_id: str) -> UploadLink:
        raise MailError(NEEDS_TEAM)

    def attachments(self, account: str, upload_id: str) -> list[Attachment]:
        raise MailError(NEEDS_TEAM)

    async def from_chat(self, files: Sequence[ChatFile]) -> list[Attachment]:
        raise MailError(NEEDS_TEAM)

    def routes(self) -> list[BaseRoute]:
        return []

    def prune(self, now: float) -> int:
        return 0
