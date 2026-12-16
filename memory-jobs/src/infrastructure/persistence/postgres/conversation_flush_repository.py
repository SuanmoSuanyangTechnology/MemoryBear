"""Read/write access for the fallback write sweep.

The tables belong to the API (``conversations``, ``apps``, ``memory_messages``,
``workspaces``); this module only reads them and advances ``conversations.
write_cursor``, which the API's own dispatcher also writes. Every query is the
one the API's ``dispatch_flush_conversation`` ran, so the cursor claim and the
context windows behave identically no matter which service is sweeping.

``memory_messages`` is declared as a Core ``Table`` by
``memory_message_model`` (no ORM class, no DDL); the mapping here reproduces the
API's ``message_to_dict`` shape exactly, because that dict is the payload the
API's write task consumes.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from src.application.ports.flush import ConversationFlushState, FlushStore
from src.domain.shared.clock import to_iso_z
from src.infrastructure.persistence.postgres.memory_message_model import (
    MEMORY_MESSAGES,
)
from src.models import Conversation, EndUser, Workspace

logger = logging.getLogger(__name__)

#: Same sliding window the API's dispatcher uses.
DEFAULT_WINDOW_SIZE = 3


def _parse_uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def message_to_dict(row: Any) -> dict[str, Any]:
    """Serialize one ``memory_messages`` row in the API's shape.

    The input is a ``sqlalchemy.Row`` (the table is a Core ``Table``, not an ORM
    class); ``_mapping`` addresses the columns by their declared names.
    """

    data = row._mapping
    return {
        "memory_message_id": str(data["id"]),
        "role": data["role"],
        "source": data["source"],
        "content": data["content"],
        "message_seq": int(data["message_seq"]),
        "should_memorize": bool(data["should_memorize"]),
        "created_at": to_iso_z(data["created_at"]) if data["created_at"] else None,
        "dialog_at": data["dialog_at"],
        "files": data["files"],
        "pruned_content": data["pruned_content"],
        "topic_entity_hint": data["topic_entity_hint"],
        "scene_boundary": data["scene_boundary"],
        "scene_summary_claimed_at": (
            to_iso_z(data["scene_summary_claimed_at"])
            if data["scene_summary_claimed_at"]
            else None
        ),
    }


class ConversationFlushRepository(FlushStore):
    """The API's flush queries over one synchronous session factory."""

    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    # ── conversations ────────────────────────────────────────────────────

    def conversation(self, conversation_id: str) -> ConversationFlushState | None:
        conversation_uuid = _parse_uuid(conversation_id)
        if conversation_uuid is None:
            return None
        with self._sessions() as session:
            row = session.execute(
                sa.select(
                    Conversation.write_cursor,
                    Conversation.user_id,
                    Conversation.workspace_id,
                ).where(Conversation.id == conversation_uuid)
            ).one_or_none()
        if row is None:
            return None
        return ConversationFlushState(
            write_cursor=int(row[0] or 0),
            end_user_id=str(row[1]) if row[1] else "",
            workspace_id=str(row[2]) if row[2] else "",
        )

    def candidate_conversation_ids(self) -> list[str]:
        """Conversations whose max message seq is ahead of their cursor."""

        max_seq = (
            sa.select(
                MEMORY_MESSAGES.c.conversation_id,
                sa.func.max(MEMORY_MESSAGES.c.message_seq).label("max_seq"),
            )
            .where(MEMORY_MESSAGES.c.conversation_id.isnot(None))
            .group_by(MEMORY_MESSAGES.c.conversation_id)
            .subquery()
        )
        statement = (
            sa.select(Conversation.id)
            .join(max_seq, Conversation.id == max_seq.c.conversation_id)
            .where(max_seq.c.max_seq > Conversation.write_cursor)
        )
        with self._sessions() as session:
            rows = session.execute(statement).scalars().all()
        return [str(row) for row in rows]

    # ── messages and cursor ──────────────────────────────────────────────

    def pending_messages(
        self, conversation_id: str, write_cursor: int
    ) -> list[dict[str, Any]]:
        conversation_uuid = _parse_uuid(conversation_id)
        if conversation_uuid is None:
            return []
        statement = (
            sa.select(
                MEMORY_MESSAGES.c.message_seq,
                MEMORY_MESSAGES.c.role,
                MEMORY_MESSAGES.c.should_memorize,
            )
            .where(
                MEMORY_MESSAGES.c.conversation_id == conversation_uuid,
                MEMORY_MESSAGES.c.message_seq > write_cursor,
            )
            # Same tie-break as ``seq_group``: the sweep groups adjacent rows by
            # seq, so a dirty history that collides on one seq must come back
            # in one contiguous run.
            .order_by(
                MEMORY_MESSAGES.c.message_seq.asc(),
                MEMORY_MESSAGES.c.created_at.asc(),
                MEMORY_MESSAGES.c.id.asc(),
            )
        )
        with self._sessions() as session:
            rows = session.execute(statement).all()
        return [
            {
                "message_seq": int(row.message_seq),
                "role": row.role,
                "should_memorize": bool(row.should_memorize),
            }
            for row in rows
        ]

    def seq_group(
        self, conversation_id: str, message_seq: int
    ) -> list[dict[str, Any]]:
        conversation_uuid = _parse_uuid(conversation_id)
        if conversation_uuid is None:
            return []
        statement = (
            sa.select(MEMORY_MESSAGES)
            .where(
                MEMORY_MESSAGES.c.conversation_id == conversation_uuid,
                MEMORY_MESSAGES.c.message_seq == message_seq,
            )
            .order_by(
                MEMORY_MESSAGES.c.created_at.asc(),
                MEMORY_MESSAGES.c.id.asc(),
            )
        )
        with self._sessions() as session:
            rows = session.execute(statement).all()
        return [message_to_dict(row) for row in rows]

    def advance_write_cursor(self, conversation_id: str, message_seq: int) -> bool:
        conversation_uuid = _parse_uuid(conversation_id)
        if conversation_uuid is None:
            return False
        statement = (
            sa.update(Conversation)
            .where(
                Conversation.id == conversation_uuid,
                Conversation.write_cursor < message_seq,
            )
            .values(write_cursor=message_seq)
            # RETURNING is the claim result: it does not depend on ORM session
            # synchronisation strategies (or on rowcount) to say whether the
            # cursor moved.
            .returning(Conversation.id)
            .execution_options(synchronize_session=False)
        )
        with self._sessions() as session:
            try:
                claimed = session.execute(statement).first() is not None
                session.commit()
            except BaseException:
                session.rollback()
                raise
        return claimed

    def claim_write_cursor(
        self, conversation_id: str, message_seq: int
    ) -> int | None:
        """Claim one seq and return the exact cursor it replaced."""

        conversation_uuid = _parse_uuid(conversation_id)
        if conversation_uuid is None:
            return None
        with self._sessions() as session:
            try:
                # Row lock: the value read here is the value the conditional
                # update sees, so the caller can safely release to it later.
                previous = session.execute(
                    sa.select(Conversation.write_cursor)
                    .where(Conversation.id == conversation_uuid)
                    .with_for_update()
                ).scalar_one_or_none()
                if previous is None or int(previous) >= message_seq:
                    session.commit()
                    return None
                session.execute(
                    sa.update(Conversation)
                    .where(Conversation.id == conversation_uuid)
                    .values(write_cursor=message_seq)
                    .execution_options(synchronize_session=False)
                )
                session.commit()
            except BaseException:
                session.rollback()
                raise
        return int(previous)

    def release_write_cursor(
        self, conversation_id: str, message_seq: int, previous_cursor: int
    ) -> bool:
        """Undo a claim when nothing was admitted for that seq."""

        conversation_uuid = _parse_uuid(conversation_id)
        if conversation_uuid is None:
            return False
        statement = (
            sa.update(Conversation)
            .where(
                Conversation.id == conversation_uuid,
                Conversation.write_cursor == message_seq,
            )
            .values(write_cursor=previous_cursor)
            # Same reason as the claim: RETURNING, not rowcount, says whether
            # the conditional update matched.
            .returning(Conversation.id)
            .execution_options(synchronize_session=False)
        )
        with self._sessions() as session:
            try:
                released = session.execute(statement).first() is not None
                session.commit()
            except BaseException:
                session.rollback()
                raise
        return released

    def cursor_complete(self, conversation_id: str) -> bool:
        conversation_uuid = _parse_uuid(conversation_id)
        if conversation_uuid is None:
            # Unknown, not "complete": the caller re-arms the marker instead of
            # dropping an id it could not verify.
            return False
        with self._sessions() as session:
            max_seq = session.execute(
                sa.select(sa.func.max(MEMORY_MESSAGES.c.message_seq)).where(
                    MEMORY_MESSAGES.c.conversation_id == conversation_uuid
                )
            ).scalar()
            cursor = session.execute(
                sa.select(Conversation.write_cursor).where(
                    Conversation.id == conversation_uuid
                )
            ).scalar_one_or_none()
        return max_seq is None or int(max_seq) <= int(cursor or 0)

    # ── context windows ──────────────────────────────────────────────────

    def context_before(
        self, conversation_id: str, target_seq: int, window_size: int = DEFAULT_WINDOW_SIZE
    ) -> list[dict[str, Any]]:
        conversation_uuid = _parse_uuid(conversation_id)
        if conversation_uuid is None:
            return []
        with self._sessions() as session:
            upstream = session.execute(
                sa.select(MEMORY_MESSAGES.c.message_seq)
                .where(
                    MEMORY_MESSAGES.c.conversation_id == conversation_uuid,
                    MEMORY_MESSAGES.c.role == "user",
                    MEMORY_MESSAGES.c.message_seq < target_seq,
                )
                .order_by(MEMORY_MESSAGES.c.message_seq.desc())
                .limit(window_size)
            ).scalars().all()
            if not upstream:
                return []
            upper_bound = min(int(value) for value in upstream)
            rows = session.execute(
                sa.select(MEMORY_MESSAGES)
                .where(
                    MEMORY_MESSAGES.c.conversation_id == conversation_uuid,
                    MEMORY_MESSAGES.c.message_seq >= upper_bound,
                    MEMORY_MESSAGES.c.message_seq < target_seq,
                )
                .order_by(
                    MEMORY_MESSAGES.c.message_seq.asc(),
                    MEMORY_MESSAGES.c.created_at.asc(),
                    MEMORY_MESSAGES.c.id.asc(),
                )
            ).all()
        return [message_to_dict(row) for row in rows]

    def context_after(
        self, conversation_id: str, target_seq: int, window_size: int = DEFAULT_WINDOW_SIZE
    ) -> list[dict[str, Any]]:
        conversation_uuid = _parse_uuid(conversation_id)
        if conversation_uuid is None:
            return []
        with self._sessions() as session:
            downstream = session.execute(
                sa.select(MEMORY_MESSAGES.c.message_seq)
                .where(
                    MEMORY_MESSAGES.c.conversation_id == conversation_uuid,
                    MEMORY_MESSAGES.c.role == "user",
                    MEMORY_MESSAGES.c.message_seq > target_seq,
                )
                .order_by(MEMORY_MESSAGES.c.message_seq.asc())
                .limit(window_size)
            ).scalars().all()
            statement = sa.select(MEMORY_MESSAGES).where(
                MEMORY_MESSAGES.c.conversation_id == conversation_uuid,
                MEMORY_MESSAGES.c.message_seq > target_seq,
            )
            if downstream:
                lower_bound = max(int(value) for value in downstream)
                statement = statement.where(
                    MEMORY_MESSAGES.c.message_seq <= lower_bound
                )
            statement = statement.order_by(
                MEMORY_MESSAGES.c.message_seq.asc(),
                MEMORY_MESSAGES.c.created_at.asc(),
                MEMORY_MESSAGES.c.id.asc(),
            )
            rows = session.execute(statement).all()
        return [message_to_dict(row) for row in rows]

    # ── workspace facts ──────────────────────────────────────────────────

    def workspace_config_id(self, workspace_id: str) -> str | None:
        workspace_uuid = _parse_uuid(workspace_id)
        if workspace_uuid is None:
            return None
        with self._sessions() as session:
            value = session.execute(
                sa.select(Workspace.memory_config).where(
                    Workspace.id == workspace_uuid,
                    Workspace.is_active.is_(True),
                )
            ).scalar_one_or_none()
        return str(value) if value is not None else None

    def end_user_tenant_id(self, end_user_id: str) -> str | None:
        """The tenant behind the end user's workspace (API QPS resolver)."""

        end_user_uuid = _parse_uuid(end_user_id)
        if end_user_uuid is None:
            # ``conversations.user_id`` is a string column; the API treats it
            # as the end-user UUID. A non-UUID value cannot be matched, so the
            # write continues with the API resolver's unlimited fallback.
            logger.warning(
                "flush sweep: end_user_id is not a UUID; QPS stays unlimited "
                "end_user=%s",
                end_user_id,
            )
            return None
        statement = (
            sa.select(Workspace.tenant_id)
            .join(EndUser, EndUser.workspace_id == Workspace.id)
            .where(
                EndUser.id == end_user_uuid,
                EndUser.is_active.is_(True),
            )
            # The ids are primary keys, so this is at most one row in a healthy
            # schema; limit anyway so a data anomaly degrades to one tenant
            # instead of failing the whole conversation.
            .limit(1)
        )
        with self._sessions() as session:
            value = session.execute(statement).scalars().first()
        return str(value) if value is not None else None


__all__ = ["ConversationFlushRepository", "message_to_dict"]