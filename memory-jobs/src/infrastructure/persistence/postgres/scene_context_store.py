"""Scene context SQL (ports the API's ``MemoryMessageRepository.get_scene_context``)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa

from src.models import MemoryMessage

_effective = (
    MemoryMessage.should_memorize.is_(True),
    MemoryMessage.role.in_(("user", "assistant")),
    sa.func.length(sa.func.trim(MemoryMessage.content)) > 0,
)


class PostgresSceneContextStore:
    """Read the scene window and persist the boundary decision."""

    def __init__(self, session_factory: Callable[[], Any]) -> None:
        self._session_factory = session_factory

    def load(
        self, *, end_user_id: str, message_id: str, history_window_size: int
    ) -> dict[str, Any] | None:
        try:
            message_uuid = uuid.UUID(str(message_id))
        except (TypeError, ValueError):
            return None
        with self._session_factory() as session:
            current = session.execute(
                sa.select(MemoryMessage.__table__).where(
                    MemoryMessage.id == message_uuid,
                    MemoryMessage.end_user_id == end_user_id,
                    MemoryMessage.role == "user",
                    MemoryMessage.should_memorize.is_(True),
                    sa.func.length(sa.func.trim(MemoryMessage.content)) > 0,
                )
            ).mappings().first()
            if current is None:
                return None

            stream = self._stream_filters(current)
            before = sa.tuple_(
                MemoryMessage.created_at, MemoryMessage.id
            ) < sa.tuple_(current["created_at"], current["id"])
            previous_valid = session.execute(
                sa.select(MemoryMessage.__table__)
                .where(*stream, before, *_effective)
                .order_by(
                    MemoryMessage.created_at.desc(), MemoryMessage.id.desc()
                )
                .limit(1)
            ).mappings().first()
            shifted = session.execute(
                sa.select(MemoryMessage.__table__)
                .where(
                    *stream,
                    MemoryMessage.role == "user",
                    MemoryMessage.should_memorize.is_(True),
                    MemoryMessage.scene_boundary == "SHIFTED",
                    before,
                )
                .order_by(
                    MemoryMessage.created_at.desc(), MemoryMessage.id.desc()
                )
                .limit(1)
            ).mappings().first()

            scene_filter = []
            if shifted is not None:
                scene_filter.append(
                    sa.tuple_(MemoryMessage.created_at, MemoryMessage.id)
                    >= sa.tuple_(shifted["created_at"], shifted["id"])
                )
            counted = (
                *stream,
                MemoryMessage.role == "user",
                MemoryMessage.should_memorize.is_(True),
                MemoryMessage.scene_boundary.in_(
                    # LLM_FALLBACK_FAILED_CONTINUE 表示 BERT 与 LLM 兜底都没给出可用
                    # 判定，两个服务都会写。白名单决定哪些消息算场景历史，漏登记会让
                    # 这些消息从场景历史里静默消失，后续判定就拿到错的上下文。
                    ("SHIFTED", "CONTINUE", "BERT_FAILED_CONTINUE", "LLM_FALLBACK_FAILED_CONTINUE")
                ),
                sa.func.length(sa.func.trim(MemoryMessage.content)) > 0,
                before,
                *scene_filter,
            )
            user_count = int(
                session.execute(
                    sa.select(sa.func.count()).select_from(MemoryMessage).where(*counted)
                ).scalar_one()
            )
            rows = session.execute(
                sa.select(MemoryMessage.content)
                .where(*counted)
                .order_by(
                    MemoryMessage.created_at.desc(), MemoryMessage.id.desc()
                )
                .limit(max(history_window_size, 1))
            ).scalars().all()

        return {
            "current_content": current["content"],
            "current_created_at": current["created_at"],
            "previous_shifted_message_id": str(shifted["id"]) if shifted else None,
            "previous_message_created_at": (
                previous_valid["created_at"] if previous_valid else None
            ),
            "current_scene_turn_count": user_count,
            "history_user_messages": list(reversed([str(value) for value in rows])),
            "existing_boundary": current["scene_boundary"],
        }

    def save_boundary(
        self, *, end_user_id: str, message_id: str, decision: str
    ) -> str | None:
        """CAS write: only fills a boundary that is still unknown."""

        try:
            message_uuid = uuid.UUID(str(message_id))
        except (TypeError, ValueError):
            return None
        with self._session_factory() as session:
            with session.begin():
                result = session.execute(
                    sa.update(MemoryMessage)
                    .where(
                        MemoryMessage.id == message_uuid,
                        MemoryMessage.end_user_id == end_user_id,
                        MemoryMessage.role == "user",
                        MemoryMessage.should_memorize.is_(True),
                        MemoryMessage.scene_boundary.is_(None),
                    )
                    .values(scene_boundary=decision)
                )
                if result.rowcount:
                    return decision
                current = session.execute(
                    sa.select(MemoryMessage.scene_boundary).where(
                        MemoryMessage.id == message_uuid,
                        MemoryMessage.end_user_id == end_user_id,
                    )
                ).scalar_one_or_none()
        return current

    def claim_summary(self, *, end_user_id: str, scene_start_message_id: str) -> bool:
        """Atomically claim a SHIFTED scene start (at most one dispatch)."""

        try:
            message_uuid = uuid.UUID(str(scene_start_message_id))
        except (TypeError, ValueError):
            return False
        with self._session_factory() as session:
            with session.begin():
                result = session.execute(
                    sa.update(MemoryMessage)
                    .where(
                        MemoryMessage.id == message_uuid,
                        MemoryMessage.end_user_id == end_user_id,
                        MemoryMessage.role == "user",
                        MemoryMessage.should_memorize.is_(True),
                        MemoryMessage.scene_boundary == "SHIFTED",
                        MemoryMessage.scene_summary_claimed_at.is_(None),
                    )
                    .values(
                        scene_summary_claimed_at=datetime.now(UTC).replace(tzinfo=None)
                    )
                )
                claimed = bool(result.rowcount)
        return claimed

    def release_summary_claim(
        self, *, end_user_id: str, scene_start_message_id: str
    ) -> bool:
        try:
            message_uuid = uuid.UUID(str(scene_start_message_id))
        except (TypeError, ValueError):
            return False
        with self._session_factory() as session:
            with session.begin():
                result = session.execute(
                    sa.update(MemoryMessage)
                    .where(
                        MemoryMessage.id == message_uuid,
                        MemoryMessage.end_user_id == end_user_id,
                        MemoryMessage.role == "user",
                        MemoryMessage.should_memorize.is_(True),
                        MemoryMessage.scene_boundary == "SHIFTED",
                        MemoryMessage.scene_summary_claimed_at.is_not(None),
                    )
                    .values(scene_summary_claimed_at=None)
                )
                released = bool(result.rowcount)
        return released

    @staticmethod
    def _stream_filters(current: dict[str, Any]):
        filters = [MemoryMessage.end_user_id == current["end_user_id"]]
        if current["conversation_id"] is not None:
            filters.append(MemoryMessage.conversation_id == current["conversation_id"])
        else:
            filters.extend(
                (
                    MemoryMessage.conversation_id.is_(None),
                    MemoryMessage.source == current["source"],
                )
            )
        return tuple(filters)


__all__ = ["PostgresSceneContextStore"]
