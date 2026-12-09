"""Original Scene interval, idle keyset and atomic claim queries over API-owned tables."""

from __future__ import annotations

import uuid
from typing import Any

import sqlalchemy as sa
from sqlalchemy import func, select, update

from src.application.ports.scene_summary import SceneSummaryMessages
from src.domain.shared.clock import utc_now_naive as utcnow_naive
from src.infrastructure.persistence.postgres.memory_message_model import MEMORY_MESSAGES
from src.infrastructure.postgres import PostgresManager

MemoryMessage = MEMORY_MESSAGES.c


class _SceneMessageQueries:
    def __init__(self, session):
        self.db = session

    @staticmethod
    def _scene_effective_filters():
        return (
            MemoryMessage.should_memorize.is_(True),
            MemoryMessage.role.in_(("user", "assistant")),
            func.length(func.trim(MemoryMessage.content)) > 0,
        )

    @staticmethod
    def _scene_summary_ready_filters():
        """摘要扫描忽略尚未完成边界判断的 user 消息。"""
        return (
            *_SceneMessageQueries._scene_effective_filters(),
            sa.or_(
                MemoryMessage.role == "assistant",
                MemoryMessage.scene_boundary.is_not(None),
            ),
        )

    @staticmethod
    def _scene_stream_filters(message: Any):
        filters = [MemoryMessage.end_user_id == message.end_user_id]
        if message.conversation_id is not None:
            filters.append(MemoryMessage.conversation_id == message.conversation_id)
        else:
            filters.extend(
                (
                    MemoryMessage.conversation_id.is_(None),
                    MemoryMessage.source == message.source,
                )
            )
        return tuple(filters)

    def claim_scene_summary(
        self,
        *,
        scene_start_message_id: str,
        end_user_id: str,
    ) -> bool:
        """原子领取一个 SHIFTED Scene 起点，保证摘要任务最多派发一次。"""
        result = self.db.execute(
            update(MEMORY_MESSAGES)
            .where(
                MemoryMessage.id == uuid.UUID(str(scene_start_message_id)),
                MemoryMessage.end_user_id == end_user_id,
                MemoryMessage.role == "user",
                MemoryMessage.should_memorize.is_(True),
                MemoryMessage.scene_boundary == "SHIFTED",
                MemoryMessage.scene_summary_claimed_at.is_(None),
            )
            .values(scene_summary_claimed_at=utcnow_naive())
        )
        return bool(result.rowcount)

    def release_scene_summary_claim(
        self,
        *,
        scene_start_message_id: str,
        end_user_id: str,
    ) -> bool:
        """释放未真正进入生成流程的领取，使其可再次被 scanner 获取。"""
        result = self.db.execute(
            update(MEMORY_MESSAGES)
            .where(
                MemoryMessage.id == uuid.UUID(str(scene_start_message_id)),
                MemoryMessage.end_user_id == end_user_id,
                MemoryMessage.role == "user",
                MemoryMessage.should_memorize.is_(True),
                MemoryMessage.scene_boundary == "SHIFTED",
                MemoryMessage.scene_summary_claimed_at.is_not(None),
            )
            .values(scene_summary_claimed_at=None)
        )
        return bool(result.rowcount)

    def load_scene_interval(
        self,
        *,
        end_user_id: str,
        scene_start_message_id: str,
        close_before_message_id: str | None,
        idle_high_watermark_message_id: str | None,
        idle_timeout_seconds: int,
        max_message_chars: int,
        close_reason: str,
    ) -> dict | None:
        start = self.db.execute(
            select(
                MemoryMessage.id,
                MemoryMessage.end_user_id,
                MemoryMessage.conversation_id,
                MemoryMessage.source,
                MemoryMessage.created_at,
                MemoryMessage.message_seq,
            ).where(
                MemoryMessage.id == uuid.UUID(scene_start_message_id),
                MemoryMessage.end_user_id == end_user_id,
                MemoryMessage.role == "user",
                MemoryMessage.should_memorize.is_(True),
                MemoryMessage.scene_boundary == "SHIFTED",
            )
        ).one_or_none()
        if start is None:
            return None

        stream_filters = self._scene_stream_filters(start)
        close = None
        if close_before_message_id:
            close = self.db.execute(
                select(
                    MemoryMessage.id,
                    MemoryMessage.created_at,
                    MemoryMessage.message_seq,
                ).where(
                    MemoryMessage.id == uuid.UUID(close_before_message_id),
                    *stream_filters,
                    MemoryMessage.role == "user",
                    MemoryMessage.should_memorize.is_(True),
                    MemoryMessage.scene_boundary == "SHIFTED",
                    sa.tuple_(
                        MemoryMessage.created_at,
                        MemoryMessage.message_seq,
                        MemoryMessage.id,
                    )
                    > sa.tuple_(start.created_at, start.message_seq, start.id),
                )
            ).one_or_none()
            if close is None:
                return None
        elif close_reason == "IDLE_TIMEOUT":
            close = self.db.execute(
                select(
                    MemoryMessage.id,
                    MemoryMessage.created_at,
                    MemoryMessage.message_seq,
                )
                .where(
                    *stream_filters,
                    MemoryMessage.role == "user",
                    MemoryMessage.should_memorize.is_(True),
                    MemoryMessage.scene_boundary == "SHIFTED",
                    sa.tuple_(
                        MemoryMessage.created_at,
                        MemoryMessage.message_seq,
                        MemoryMessage.id,
                    )
                    > sa.tuple_(start.created_at, start.message_seq, start.id),
                )
                .order_by(
                    MemoryMessage.created_at.asc(),
                    MemoryMessage.message_seq.asc(),
                    MemoryMessage.id.asc(),
                )
                .limit(1)
            ).one_or_none()

        conditions = [
            *stream_filters,
            sa.tuple_(
                MemoryMessage.created_at,
                MemoryMessage.message_seq,
                MemoryMessage.id,
            )
            >= sa.tuple_(start.created_at, start.message_seq, start.id),
            *(
                self._scene_summary_ready_filters()
                if close_reason == "IDLE_TIMEOUT" and close is None
                else self._scene_effective_filters()
            ),
        ]
        if close is not None:
            conditions.append(
                sa.tuple_(
                    MemoryMessage.created_at,
                    MemoryMessage.message_seq,
                    MemoryMessage.id,
                )
                < sa.tuple_(close.created_at, close.message_seq, close.id)
            )
        rows = list(
            self.db.execute(
                select(
                    MemoryMessage.id,
                    MemoryMessage.role,
                    func.left(
                        MemoryMessage.content,
                        max(int(max_message_chars), 1),
                    ).label("content"),
                    MemoryMessage.created_at,
                )
                .where(*conditions)
                .order_by(
                    MemoryMessage.created_at.asc(),
                    MemoryMessage.message_seq.asc(),
                    MemoryMessage.id.asc(),
                )
            ).all()
        )
        if not rows:
            return None
        if close_reason == "IDLE_TIMEOUT" and close is None:
            last = rows[-1]
            if idle_high_watermark_message_id != str(last.id):
                return None
            if (utcnow_naive() - last.created_at).total_seconds() < idle_timeout_seconds:
                return None
        return {
            "messages": [
                {
                    "id": str(row.id),
                    "role": row.role,
                    "content": row.content,
                    "created_at": row.created_at,
                }
                for row in rows
            ],
            "conversation_id": str(start.conversation_id) if start.conversation_id else None,
            "close_reason": "SHIFTED" if close is not None else close_reason,
        }

    @staticmethod
    def _latest_shifted_scene_start_statements(
        *,
        after_created_at=None,
        after_id=None,
        batch_size: int | None = None,
    ):
        start = MEMORY_MESSAGES.alias(name="scene_start")

        # Match the existing partial indexes' `should_memorize = TRUE` predicate.
        shifted_filters = (
            start.c.role == "user",
            start.c.should_memorize == sa.true(),
            start.c.scene_boundary == "SHIFTED",
            start.c.scene_summary_claimed_at.is_(None),
        )

        def later_shifted_exists(*, conversation_stream: bool):
            later = MEMORY_MESSAGES.alias(name="later_shift")
            stream_conditions = (
                (later.c.conversation_id == start.c.conversation_id,)
                if conversation_stream
                else (
                    later.c.conversation_id.is_(None),
                    later.c.source == start.c.source,
                )
            )
            return (
                select(later.c.id)
                .where(
                    later.c.end_user_id == start.c.end_user_id,
                    later.c.role == "user",
                    later.c.should_memorize == sa.true(),
                    later.c.scene_boundary == "SHIFTED",
                    *stream_conditions,
                    sa.tuple_(later.c.created_at, later.c.id)
                    > sa.tuple_(start.c.created_at, start.c.id),
                )
                .exists()
            )

        columns = (
            start.c.id.label("id"),
            start.c.end_user_id.label("end_user_id"),
            start.c.conversation_id.label("conversation_id"),
            start.c.source.label("source"),
            start.c.created_at.label("created_at"),
        )

        def last_ready_message_lateral(name: str, *, conversation_stream: bool):
            message = MEMORY_MESSAGES.alias(name=f"{name}_message")
            stream_conditions = (
                (message.c.conversation_id == start.c.conversation_id,)
                if conversation_stream
                else (
                    message.c.conversation_id.is_(None),
                    message.c.source == start.c.source,
                )
            )
            return (
                select(
                    message.c.id.label("last_message_id"),
                    message.c.created_at.label("last_message_at"),
                )
                .where(
                    message.c.end_user_id == start.c.end_user_id,
                    *stream_conditions,
                    message.c.should_memorize == sa.true(),
                    message.c.role.in_(("user", "assistant")),
                    func.length(func.trim(message.c.content)) > 0,
                    sa.or_(
                        message.c.role == "assistant",
                        message.c.scene_boundary.is_not(None),
                    ),
                    sa.tuple_(message.c.created_at, message.c.id)
                    >= sa.tuple_(start.c.created_at, start.c.id),
                )
                .order_by(message.c.created_at.desc(), message.c.id.desc())
                .limit(1)
                .correlate(start)
                .lateral(name)
            )

        cursor_filter = ()
        if after_created_at is not None and after_id is not None:
            cursor_filter = (
                sa.tuple_(start.c.created_at, start.c.id)
                > sa.tuple_(after_created_at, uuid.UUID(str(after_id))),
            )

        conversation_last = last_ready_message_lateral(
            "conversation_last",
            conversation_stream=True,
        )
        source_last = last_ready_message_lateral(
            "source_last",
            conversation_stream=False,
        )
        conversation_streams = (
            select(
                *columns,
                conversation_last.c.last_message_id,
                conversation_last.c.last_message_at,
            )
            .outerjoin(conversation_last, sa.true())
            .where(
                *shifted_filters,
                start.c.conversation_id.is_not(None),
                ~later_shifted_exists(conversation_stream=True),
                *cursor_filter,
            )
            .order_by(start.c.created_at.asc(), start.c.id.asc())
        )
        source_streams = (
            select(
                *columns,
                source_last.c.last_message_id,
                source_last.c.last_message_at,
            )
            .outerjoin(source_last, sa.true())
            .where(
                *shifted_filters,
                start.c.conversation_id.is_(None),
                ~later_shifted_exists(conversation_stream=False),
                *cursor_filter,
            )
            .order_by(start.c.created_at.asc(), start.c.id.asc())
        )
        if batch_size is not None:
            size = max(int(batch_size), 1)
            conversation_streams = conversation_streams.limit(size)
            source_streams = source_streams.limit(size)
        return conversation_streams, source_streams

    def _latest_shifted_scene_start_batch(
        self,
        *,
        after_created_at=None,
        after_id=None,
        batch_size: int,
    ) -> list:
        starts = []
        statements = self._latest_shifted_scene_start_statements(
            after_created_at=after_created_at,
            after_id=after_id,
            batch_size=batch_size,
        )
        for statement in statements:
            starts.extend(self.db.execute(statement).all())
        starts.sort(key=lambda row: (row.created_at, row.id))
        return starts[:batch_size]

    def _load_scene_configs(self, end_user_ids: set[str]) -> dict[str, object | None]:
        """一次查询加载当前批次涉及的 workspace Scene 配置。"""
        from src.models import EndUser, Workspace
        from src.models import MemoryConfigRow as MemoryConfig

        valid_ids = []
        configs: dict[str, object | None] = {end_user_id: None for end_user_id in end_user_ids}
        for end_user_id in end_user_ids:
            try:
                valid_ids.append(uuid.UUID(end_user_id))
            except ValueError:
                continue
        if not valid_ids:
            return configs

        rows = self.db.execute(
            select(
                EndUser.id.label("end_user_id"),
                MemoryConfig.config_id.label("config_id"),
                MemoryConfig.scene_idle_timeout_seconds.label("scene_idle_timeout_seconds"),
            )
            .join(Workspace, EndUser.workspace_id == Workspace.id)
            .join(MemoryConfig, Workspace.memory_config == MemoryConfig.config_id)
            .where(EndUser.id.in_(valid_ids), EndUser.is_active.is_(True))
        ).all()
        for row in rows:
            configs[str(row.end_user_id)] = row
        return configs

    def list_idle_scene_candidates(
        self,
        limit: int = 100,
        *,
        batch_size: int = 200,
        scan_budget: int = 2000,
        after_created_at=None,
        after_id=None,
    ) -> dict:
        """按 keyset 游标分批扫描 idle Scene，并限制单轮扫描总量。"""
        candidate_limit = max(int(limit), 1)
        max_scanned = max(int(scan_budget), 1)
        page_size = min(max(int(batch_size), 1), max_scanned)
        configs = {}
        candidates = []
        scanned = 0
        cursor_created_at = after_created_at
        cursor_id = after_id
        exhausted = False

        while scanned < max_scanned and len(candidates) < candidate_limit:
            fetch_size = min(page_size, max_scanned - scanned)
            starts = self._latest_shifted_scene_start_batch(
                after_created_at=cursor_created_at,
                after_id=cursor_id,
                batch_size=fetch_size,
            )
            if not starts:
                exhausted = True
                break

            missing_config_ids = {
                start.end_user_id for start in starts if start.end_user_id not in configs
            }
            if missing_config_ids:
                configs.update(self._load_scene_configs(missing_config_ids))

            for start in starts:
                cursor_created_at = start.created_at
                cursor_id = start.id
                scanned += 1
                end_user_id = start.end_user_id
                config = configs[end_user_id]
                if config is None:
                    continue
                if start.last_message_id is None or start.last_message_at is None:
                    continue
                idle_seconds = (utcnow_naive() - start.last_message_at).total_seconds()
                if idle_seconds < config.scene_idle_timeout_seconds:
                    continue

                candidates.append(
                    {
                        "end_user_id": end_user_id,
                        "config_id": str(config.config_id),
                        "scene_start_message_id": str(start.id),
                        "idle_high_watermark_message_id": str(start.last_message_id),
                    }
                )
                if len(candidates) >= candidate_limit:
                    break

            if len(candidates) >= candidate_limit or scanned >= max_scanned:
                break
            if len(starts) < fetch_size:
                exhausted = True
                break

        next_cursor = None
        if cursor_created_at is not None and cursor_id is not None:
            next_cursor = {
                "created_at": cursor_created_at,
                "id": str(cursor_id),
            }
        return {
            "candidates": candidates,
            "scanned": scanned,
            "next_cursor": next_cursor,
            "exhausted": exhausted,
        }


class PostgresSceneSummaryMessages(SceneSummaryMessages):
    def __init__(self, postgres: PostgresManager):
        self._postgres = postgres

    def load_interval(self, **parameters):
        with self._postgres.session() as session:
            return _SceneMessageQueries(session).load_scene_interval(**parameters)

    def scan_and_claim(self, **parameters):
        with self._postgres.session() as session:
            queries = _SceneMessageQueries(session)
            result = queries.list_idle_scene_candidates(**parameters)
            result["claimed"] = [
                candidate
                for candidate in result["candidates"]
                if queries.claim_scene_summary(
                    scene_start_message_id=candidate["scene_start_message_id"],
                    end_user_id=candidate["end_user_id"],
                )
            ]
            return result

    def release_claim(self, *, scene_start_message_id, end_user_id):
        with self._postgres.session() as session:
            _SceneMessageQueries(session).release_scene_summary_claim(
                scene_start_message_id=scene_start_message_id, end_user_id=end_user_id
            )
