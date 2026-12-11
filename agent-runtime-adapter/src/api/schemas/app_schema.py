"""Request schemas for app-bound and builder-plane endpoints."""

from __future__ import annotations

from pydantic import BaseModel, Field

from .session_schema import (
    MAX_ATTACHMENTS_PER_TURN,
    Attachment,
)


class AppChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=200_000)
    conversation_id: str = Field(min_length=1, max_length=64)
    release_id: str | None = Field(default=None, max_length=64)
    draft: bool = False
    end_user_id: str | None = Field(default=None, max_length=64)
    title: str = Field(default="应用会话", min_length=1, max_length=200)
    attachments: list[Attachment] = Field(
        default_factory=list, max_length=MAX_ATTACHMENTS_PER_TURN
    )


class CreateBuilderSessionRequest(BaseModel):
    model_config_id: str = Field(min_length=1, max_length=64)
    title: str = Field(default="创建助手", min_length=1, max_length=200)


__all__ = ["AppChatRequest", "CreateBuilderSessionRequest"]
