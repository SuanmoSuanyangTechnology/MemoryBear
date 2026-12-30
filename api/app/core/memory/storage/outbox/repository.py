"""Short synchronous PG transactions exposed through a non-blocking async facade."""

import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.core.memory.storage.outbox.exceptions import OutboxConflictError
from app.core.memory.storage.outbox.types import (
    MAX_ATTEMPTS,
    ClaimedEvent,
    OutboxEventInput,
)
from app.db import SessionLocal
from app.models.outbox_model import OutboxEvent

events = OutboxEvent.__table__


def db_now():
    return sa.func.timezone("utc", sa.func.clock_timestamp())


def create_repository() -> "OutboxRepository":
    """Build the default repository from the project's synchronous DB pool."""
    return OutboxRepository(
        SessionLocal,
        processing_timeout=settings.OUTBOX_PROCESSING_TIMEOUT_SECONDS,
        retention_days=settings.OUTBOX_RETENTION_DAYS,
        failed_retention_days=settings.OUTBOX_FAILED_RETENTION_DAYS,
        error_max_length=settings.OUTBOX_ERROR_MAX_LENGTH,
    )


class OutboxRepository:
    def __init__(self, sessions: sessionmaker[Session], *,
                 processing_timeout: int = 300, retention_days: int = 30,
                 failed_retention_days: int = 60, error_max_length: int = 4096):
        if not 30 <= processing_timeout <= 3600:
            raise ValueError("processing_timeout must be between 30 and 3600 seconds")
        if not all(1 <= days <= 3650 for days in (retention_days, failed_retention_days)):
            raise ValueError("retention must be between 1 and 3650 days")
        if not 64 <= error_max_length <= 16384:
            raise ValueError("error_max_length must be between 64 and 16384")
        self.sessions = sessions
        self.processing_timeout = processing_timeout
        self.retention_days = retention_days
        self.failed_retention_days = failed_retention_days
        self.error_max_length = error_max_length

    async def enqueue_many(self, inputs: list[OutboxEventInput]) -> list[UUID]:
        if not inputs:
            return []
        return await asyncio.to_thread(self._enqueue_many, inputs)

    def _enqueue_many(self, inputs: list[OutboxEventInput]) -> list[UUID]:
        unique = {}
        for item in inputs:
            if item.id in unique and unique[item.id] != item:
                raise OutboxConflictError("Conflicting event ID in batch")
            unique[item.id] = item
        # Consistent insert order avoids reversed-batch idempotency deadlocks.
        ordered = sorted(unique.values(), key=lambda item: item.id.int)
        with self.sessions.begin() as session:
            for offset in range(0, len(ordered), 1000):
                chunk = ordered[offset:offset + 1000]
                session.execute(insert(events).values([
                    {"id": item.id, "label": item.label.value, "node_id": item.node_id,
                     "operation": item.operation.value} for item in chunk
                ]).on_conflict_do_nothing(index_elements=[events.c.id]))
                rows = session.execute(sa.select(
                    events.c.id, events.c.label, events.c.node_id, events.c.operation,
                ).where(events.c.id.in_([item.id for item in chunk]))).mappings().all()
                if len(rows) != len(chunk):
                    raise RuntimeError("Event removed during idempotency verification")
                for row in rows:#若调用方确定不传入id，有默认uuid生成，可优化此处
                    item = unique[row["id"]]
                    if (row["label"], row["node_id"], row["operation"]) != (
                            item.label.value, item.node_id, item.operation.value):
                        raise OutboxConflictError("Event ID already has different business fields")
        return [item.id for item in inputs]

    async def claim_batch(self, worker_id: str, limit: int) -> list[ClaimedEvent]:
        if not worker_id or len(worker_id) > 128 or not 1 <= limit <= 1000:
            raise ValueError("Invalid worker ID or claim batch size")
        return await asyncio.to_thread(self._claim_batch, worker_id, limit)

    def _claim_batch(self, worker_id: str, limit: int) -> list[ClaimedEvent]:
        other = events.alias("other_event")
        has_processing = sa.exists(sa.select(1).where(
            other.c.label == events.c.label, other.c.node_id == events.c.node_id,
            other.c.status == "processing",
        ))
        # 每节点只有队首可领取：sequence 唯一且非空，
        # sequence = 同节点 pending 的最小 sequence 与“不存在更早 pending”等价，
        # 且 min/max 都能走 ix_memory_outbox_pending_node (label, node_id, sequence)
        # WHERE status = 'pending' 的部分索引。
        node_queue = events.alias("node_queue")
        same_node_pending = (
            node_queue.c.label == events.c.label, node_queue.c.node_id == events.c.node_id,
            node_queue.c.status == "pending",
        )
        first_pending = sa.select(
            sa.func.min(node_queue.c.sequence),
        ).where(*same_node_pending).scalar_subquery()
        # 队列尾：本次投影成功后可一并收敛的上界。必须和领取同一条语句取，
        # 不能另发一条查询——两次查询之间新入队的行，其 Neo4j 提交可能晚于
        # 本次回读，覆盖它就是丢更新。
        queue_tip = sa.select(
            sa.func.max(node_queue.c.sequence),
        ).where(*same_node_pending).scalar_subquery()
        claimed = []
        with self.sessions.begin() as session:
            rows = session.execute(sa.select(
                events, queue_tip.label("queue_tip"),
            ).where(
                events.c.status == "pending", events.c.sequence == first_pending,
                ~has_processing,
            ).order_by(events.c.sequence).limit(limit).with_for_update(
                skip_locked=True, of=events,
            )).mappings().all()
            for row in rows:
                token = uuid4()
                try:
                    with session.begin_nested():
                        result = session.execute(sa.update(events).where(
                            events.c.id == row["id"], events.c.status == "pending",
                        ).values(status="processing", locked_by=worker_id, claim_token=token,
                                 locked_at=db_now(), heartbeat_at=db_now(), updated_at=db_now()))
                except IntegrityError as exc:
                    if "uq_memory_outbox_processing_node" not in str(exc.orig):
                        raise
                    continue
                if result.rowcount:
                    claimed.append(ClaimedEvent(
                        id=row["id"], sequence=row["sequence"], label=row["label"],
                        node_id=row["node_id"], operation=row["operation"],
                        attempt_count=row["attempt_count"], claim_token=token,
                        queue_tip=row["queue_tip"] or row["sequence"],
                    ))
        return claimed

    def _owner(self, event_id: UUID, token: UUID):
        return sa.and_(
            events.c.id == event_id, events.c.status == "processing", events.c.claim_token == token,
            events.c.heartbeat_at > db_now() - timedelta(seconds=self.processing_timeout),
        )

    async def heartbeat(self, event_id: UUID, claim_token: UUID) -> bool:
        return await asyncio.to_thread(self._heartbeat, event_id, claim_token)

    def _heartbeat(self, event_id: UUID, claim_token: UUID) -> bool:
        with self.sessions.begin() as session:
            result = session.execute(sa.update(events).where(
                self._owner(event_id, claim_token),
            ).values(heartbeat_at=db_now(), updated_at=db_now()))
            return bool(result.rowcount)

    async def begin_attempt(self, event_id: UUID, claim_token: UUID) -> int | None:
        return await asyncio.to_thread(self._begin_attempt, event_id, claim_token)

    def _begin_attempt(self, event_id: UUID, claim_token: UUID) -> int | None:
        with self.sessions.begin() as session:
            return session.execute(sa.update(events).where(
                self._owner(event_id, claim_token), events.c.attempt_count < MAX_ATTEMPTS,
            ).values(attempt_count=events.c.attempt_count + 1, updated_at=db_now())
                .returning(events.c.attempt_count)).scalar_one_or_none()

    @staticmethod
    def _terminal(status: str, error: str | None = None) -> dict:
        return dict(status=status, locked_by=None, claim_token=None, locked_at=None,
                    heartbeat_at=None, updated_at=db_now(), last_error=error,
                    processed_at=db_now() if status == "processed" else None,
                    failed_at=db_now() if status == "failed" else None)

    async def mark_processed(self, claim: ClaimedEvent) -> bool:
        return await self._finish(claim.id, claim.claim_token, "processed", None, claim)

    async def mark_failed(self, event_id: UUID, claim_token: UUID, error: str) -> bool:
        return await self._finish(event_id, claim_token, "failed",
                                  error[:self.error_max_length])

    async def _finish(self, event_id, token, status, error, claim=None) -> bool:
        return await asyncio.to_thread(
            self._finish_sync, event_id, token, status, error, claim)

    def _finish_sync(self, event_id, token, status, error, claim=None) -> bool:
        with self.sessions.begin() as session:
            result = session.execute(sa.update(events).where(
                self._owner(event_id, token),
            ).values(**self._terminal(status, error)))
            # 只有确认成功（rowcount 非零）且状态为 processed 才推进覆盖：
            # 确认失败意味着租约已易主，绝不能顺带把别人该做的行吃掉。
            if result.rowcount and status == "processed" and claim is not None:
                self._supersede(session, claim)
            return bool(result.rowcount)

    @staticmethod
    def _supersede(session: Session, claim: ClaimedEvent) -> int:
        """把本次回读已经覆盖的同节点 pending 行一并收敛为 processed。

        投影回读的是 Neo4j 当前态，所以领取时已在队列里的同节点行，其写入
        必然早于本次回读，结果为它们共享。物理删除是盲删（不回读 Neo4j），
        不能吃掉之后可能重建该节点的状态事件，只收敛 delete 行。
        """

        # 领取时已保证同节点没有更早的可见 pending 行；queue_tip 等于自身
        # sequence 说明领取瞬间没有其他排队行。此时下面的 UPDATE 只会匹配
        # 已经变成 processing 的这一行本身（不满足 status='pending'），必然
        # 0 行，直接跳过这次往返。
        if claim.queue_tip <= claim.sequence:
            return 0
        scope = [
            events.c.label == claim.label,
            events.c.node_id == claim.node_id,
            events.c.status == "pending",
            events.c.sequence <= claim.queue_tip,
        ]
        if claim.operation == "delete":
            scope.append(events.c.operation == "delete")
        return session.execute(sa.update(events).where(*scope)
                               .values(**OutboxRepository._terminal("processed"))).rowcount

    async def mark_expired_failed(self, limit: int) -> int:
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        return await asyncio.to_thread(self._mark_expired_failed, limit)

    def _mark_expired_failed(self, limit: int) -> int:
        with self.sessions.begin() as session:
            expired = session.execute(sa.select(events.c.id).where(
                events.c.status == "processing",
                events.c.heartbeat_at <= db_now() - timedelta(seconds=self.processing_timeout),
            ).order_by(events.c.heartbeat_at).limit(limit).with_for_update(skip_locked=True)).scalars().all()
            if not expired:
                return 0
            result = session.execute(sa.update(events).where(events.c.id.in_(expired)).values(
                **self._terminal("failed", "ProcessingHeartbeatExpired"[:self.error_max_length]),
            ))
            return result.rowcount

    async def cleanup(self, batch_size: int) -> dict[str, int]:
        if not 1 <= batch_size <= 1000:
            raise ValueError("batch_size must be between 1 and 1000")
        return await asyncio.to_thread(self._cleanup, batch_size)

    def _cleanup(self, batch_size: int) -> dict[str, int]:
        counts = {}
        with self.sessions.begin() as session:
            for status, column, days in (
                ("processed", events.c.processed_at, self.retention_days),
                ("failed", events.c.failed_at, self.failed_retention_days),
            ):
                ids = session.execute(sa.select(events.c.id).where(
                    events.c.status == status, column < db_now() - timedelta(days=days),
                ).order_by(column).limit(batch_size).with_for_update(skip_locked=True)).scalars().all()
                if ids:
                    result = session.execute(sa.delete(events).where(events.c.id.in_(ids)))
                    counts[status] = result.rowcount
                else:
                    counts[status] = 0
        return counts
