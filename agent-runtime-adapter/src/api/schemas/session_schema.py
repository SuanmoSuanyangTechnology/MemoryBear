"""Request schemas for the workbench session API."""

from __future__ import annotations

import re

from pydantic import BaseModel, Field, field_validator, model_validator

MAX_ATTACHMENTS_PER_TURN = 5
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
# 4 * ceil(n/3) is the exact base64 length for an n-byte payload; anything
# longer than this encodes more than the 10 MiB per-file budget.
MAX_ATTACHMENT_BASE64_CHARS = (MAX_ATTACHMENT_BYTES + 2) // 3 * 4
_MEDIA_TYPE_PATTERN = re.compile(r"^[A-Za-z0-9][\w.+-]*/[A-Za-z0-9][\w.+-]*$")


class Attachment(BaseModel):
    file_name: str = Field(min_length=1, max_length=255)
    media_type: str = Field(min_length=3, max_length=255)
    data_base64: str = Field(min_length=1, max_length=MAX_ATTACHMENT_BASE64_CHARS)

    @field_validator("media_type")
    @classmethod
    def validate_media_type(cls, value: str) -> str:
        if not _MEDIA_TYPE_PATTERN.match(value):
            raise ValueError("media_type must look like type/subtype")
        return value


class CreateSessionRequest(BaseModel):
    title: str = Field(default="新会话", min_length=1, max_length=200)
    model_config_id: str = Field(min_length=1, max_length=64)
    target_type: str = Field(default="runtime", pattern=r"^(runtime|app)$")
    require_approval_tools: list[str] = Field(default_factory=list, max_length=32)


class RenameSessionRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class ChatRequest(BaseModel):
    prompt: str = Field(default="", max_length=200_000)
    attachments: list[Attachment] = Field(
        default_factory=list, max_length=MAX_ATTACHMENTS_PER_TURN
    )

    @model_validator(mode="after")
    def validate_content(self) -> ChatRequest:
        if not self.prompt.strip() and not self.attachments:
            raise ValueError("prompt or attachments is required")
        return self


class ApproveRequest(BaseModel):
    approved: bool
    feedback: str = Field(default="", max_length=4000)


__all__ = [
    "MAX_ATTACHMENTS_PER_TURN",
    "MAX_ATTACHMENT_BASE64_CHARS",
    "MAX_ATTACHMENT_BYTES",
    "ApproveRequest",
    "Attachment",
    "ChatRequest",
    "CreateSessionRequest",
    "RenameSessionRequest",
]
