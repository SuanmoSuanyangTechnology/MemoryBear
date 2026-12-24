"""平台用量仅在主库短事务内写入。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from redbear_model import UsageEvent
from sqlalchemy import RowMapping, Select, func, literal, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import ModelChannel
from ..models import ModelUsageRecord as Record

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Binding:
    channel_id: UUID
    updated_at: datetime | None
    cooldown_until_ms: int | None


def _authorized(tenant_id: UUID) -> Select:
    return select(
        ModelChannel.id,
        ModelChannel.updated_at,
        ModelChannel.tenant_id,
        ModelChannel.cooldown_until_ms,
    ).where(
        ModelChannel.tenant_id == tenant_id,
        ModelChannel.provider == "speedbear",
        ModelChannel.source == "platform",
        ModelChannel.is_active.is_(True),
        ModelChannel.api_base.is_(None),
        func.jsonb_typeof(ModelChannel.extra) == "object",
        ~ModelChannel.extra.op("?")("revoked"),
    )


async def platform_binding(db: AsyncSession, tenant_id: UUID) -> Binding | None:
    # 开通迁移对租户的平台绑定已有部分唯一索引。保留数据库原精度，不能用缓存毫秒数复核。
    row = (await db.execute(_authorized(tenant_id))).one_or_none()
    return Binding(row.id, row.updated_at, row.cooldown_until_ms) if row is not None else None


@dataclass(frozen=True)
class Attempt:
    event: UsageEvent
    invocation_id: UUID
    price_version_id: str | None
    dispatch_at: datetime
    workspace_id: UUID | None
    source: str = "platform"


async def _read(db: AsyncSession, event: UsageEvent) -> Record | None:
    async with asyncio.timeout(2), db.begin():
        return await db.scalar(
            select(Record)
            .where(Record.tenant_id == event.tenant_id, Record.event_id == event.event_id)
            .execution_options(populate_existing=True)
        )


async def reserve(
    db: AsyncSession,
    binding: Binding,
    attempt: Attempt,
    *,
    capability: str,
    ledger_mode: str,
    cutover_version: int,
) -> bool:
    """仅原执行者成功插入、且提交结果明确时授权发送。"""
    event = attempt.event
    authorized = (
        _authorized(event.tenant_id)
        .where(
            ModelChannel.id == binding.channel_id,
            ModelChannel.updated_at.is_not_distinct_from(binding.updated_at),
        )
        .with_for_update(read=True)
        .cte("authorized")
    )
    detail: dict[str, str | int] = {
        "source": "platform",
        "billing_version": 1,
        "ledger_mode": ledger_mode,
        "cutover_version": cutover_version,
    }
    if attempt.workspace_id is not None:
        detail["workspace_id"] = str(attempt.workspace_id)
    values = event.model_dump(exclude={"ts_ms", "tenant_id", "channel_id"})
    values.update(
        # 以本次核价能力写入，语音不扩展旧的调用统计事件协议。
        capability=capability,
        invocation_id=attempt.invocation_id,
        price_version_id=attempt.price_version_id,
        created_at=attempt.dispatch_at.replace(tzinfo=None),
        status="pending",
        metering_state="pending",
        metering_detail=detail,
        input_tokens=None,
        output_tokens=None,
    )
    table = Record.metadata.tables[Record.__tablename__]
    columns = [literal(value, type_=table.c[key].type) for key, value in values.items()]
    statement = (
        insert(table)
        .from_select(
            ["tenant_id", "channel_id", *values],
            select(authorized.c.tenant_id, authorized.c.id, *columns),
        )
        .on_conflict_do_nothing(index_elements=["event_id"])
        .returning(table.c.event_id)
    )
    try:
        async with asyncio.timeout(3), db.begin():
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            await db.execute(text("SET LOCAL lock_timeout = '1s'"))
            inserted = await db.scalar(statement)
        if inserted == event.event_id:
            return True
    except (SQLAlchemyError, OSError, TimeoutError):
        await db.rollback()
    try:
        existing = await _read(db, event)
        reason = "duplicate or ambiguous commit" if existing is not None else "not inserted"
    except (SQLAlchemyError, OSError, TimeoutError):
        reason = "unknown commit"
    logger.warning("platform usage denied event=%s reason=%s", event.event_id, reason)
    return False


async def finish(
    db: AsyncSession,
    attempt: Attempt,
    *,
    status: str,
    state: str,
    input_tokens: int | None,
    output_tokens: int | None,
    latency_ms: int,
    error_type: str | None,
    receipt: dict[str, str | int],
    completed_at: datetime | None,
    call_status: str | None = None,
) -> bool:
    """同一次回写最多重试一次，提交状态不明先回读，已完成行只比对。"""
    result: dict[str, object] = dict(
        status=status,
        metering_state=state,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        latency_ms=latency_ms,
        error_type=error_type,
        call_status=(call_status or status) if completed_at is not None else None,
        call_completed_at=completed_at,
    )
    return await _complete(db, attempt, result, receipt)


async def complete_call(db: AsyncSession, attempt: Attempt, status: str, at: datetime) -> bool:
    """分批结束或后续发送被拦截时，只补最后已发请求的调用终态。"""
    return await _complete(db, attempt, {"call_status": status, "call_completed_at": at}, None)


async def _complete(
    db: AsyncSession,
    attempt: Attempt,
    result: dict[str, object],
    receipt: dict[str, str | int] | None,
) -> bool:
    event = attempt.event
    identity = dict(
        tenant_id=event.tenant_id,
        event_id=event.event_id,
        invocation_id=attempt.invocation_id,
        channel_id=event.channel_id,
        price_version_id=attempt.price_version_id,
    )
    expected = ("pending",) if receipt is not None else ("ready", "review")
    update_row = (
        update(Record)
        .filter_by(**identity)
        .where(
            Record.metering_detail["source"].astext == "platform",
            Record.metering_state.in_(expected),
            Record.call_status.is_(None),
        )
        .values(**result)
        .returning(Record.id)
    )
    if attempt.source == "probe":
        values = event.model_dump(exclude={"ts_ms"})
        values.update(result)
        values.update(
            invocation_id=attempt.invocation_id,
            created_at=attempt.dispatch_at.replace(tzinfo=None),
            metering_detail={"source": "probe", "receipt": receipt},
        )
        statement = (
            insert(Record)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[Record.event_id])
            .returning(Record.id)
        )
    elif receipt is not None:
        statement = update_row.values(
            metering_detail=Record.metering_detail.concat({"receipt": receipt})
        )
    else:
        statement = update_row
    for _ in range(2):
        try:
            async with asyncio.timeout(2), db.begin():
                written = await db.scalar(statement)
            if written is not None:
                return True
        except (SQLAlchemyError, OSError, TimeoutError):
            await db.rollback()
        try:
            row = await _read(db, event)
        except (SQLAlchemyError, OSError, TimeoutError):
            break
        if row is None and attempt.source == "probe":
            continue
        if (
            row is None
            or not isinstance(row.metering_detail, dict)
            or row.metering_detail.get("source") != attempt.source
            or any(getattr(row, k) != v for k, v in identity.items())
        ):
            break
        if row.metering_state not in expected or row.call_status is not None:
            if (receipt is None or row.metering_detail.get("receipt") == receipt) and all(
                getattr(row, k) == v for k, v in result.items()
            ):
                return True
            break
    logger.error("platform usage conflict or incomplete write event=%s", event.event_id)
    return False


async def ready_page(db: AsyncSession, after_id: int, limit: int) -> Sequence[RowMapping]:
    rows = await db.execute(
        select(Record.__table__)
        .where(Record.metering_state == "ready", Record.id > after_id)
        .order_by(Record.id)
        .limit(limit)
    )
    return rows.mappings().all()


async def overdue_page(
    db: AsyncSession, before: datetime, limit: int, after: tuple[datetime, int] | None = None
) -> Sequence[RowMapping]:
    query = select(Record.__table__).where(
        Record.metering_state == "pending", Record.created_at < before
    )
    if after is not None:
        query = query.where(tuple_(Record.created_at, Record.id) > after)
    rows = await db.execute(query.order_by(Record.created_at, Record.id).limit(limit))
    return rows.mappings().all()
