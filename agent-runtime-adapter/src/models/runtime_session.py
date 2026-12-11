"""Binding row: the authoritative workbench session metadata.

The remote runtime owns engine sessions, trajectories, sandboxes, approvals and
usage; this table only holds the MemoryBear-side binding (ownership, title,
selected model, normalized status, timestamps).
"""

from __future__ import annotations

from sqlalchemy import BigInteger, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class RuntimeSession(Base):
    __tablename__ = "runtime_sessions"
    __table_args__ = (
        # One binding per (tenant, workspace, app, release, caller conversation);
        # NULL app_id rows (workbench chats) stay outside the constraint.
        Index(
            "ux_runtime_sessions_app_binding",
            "tenant_id",
            "workspace_id",
            "app_id",
            "app_release_id",
            "external_key",
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    workspace_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(200))
    target_type: Mapped[str] = mapped_column(
        String(16), default="runtime", server_default="runtime"
    )
    app_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    app_release_id: Mapped[str] = mapped_column(
        String(36), default="", server_default=""
    )
    # Caller-side conversation key (AS conversation id); "" for workbench chats.
    external_key: Mapped[str] = mapped_column(
        String(64), default="", server_default=""
    )
    end_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model_config_id: Mapped[str] = mapped_column(String(36))
    engine_session_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, unique=True
    )
    runtime_session_status: Mapped[str] = mapped_column(
        String(24), default="idle", server_default="idle"
    )
    require_approval_tools: Mapped[str] = mapped_column(
        Text, default="[]", server_default="[]"
    )
    token_expires_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[int] = mapped_column(BigInteger, index=True)
