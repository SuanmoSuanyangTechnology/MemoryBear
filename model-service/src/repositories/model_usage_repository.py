"""平台用量仅在主库短事务内写入。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from redbear_model import UsageEvent
from sqlalchemy import (
    RowMapping,
    Select,
    String,
    and_,
    cast,
    func,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import ModelChannel
from ..models import ModelUsageRecord as Record
from ..models.model_usage_record import UNSETTLED_USAGE_FILTER
from ..services.billing_stream import publish_terminal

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
    started_at: datetime | None = None
    batch_index: int = 1


async def _read(db: AsyncSession, event: UsageEvent) -> Record | None:
    async with asyncio.timeout(2), db.begin():
        return await db.scalar(
            select(Record)
            .where(Record.tenant_id == event.tenant_id, Record.event_id == event.event_id)
            .execution_options(populate_existing=True)
        )


# Q5 压测起点，不预占金额；租约过期不释放未确认的调用。
MAX_UNSETTLED = 20


class AdmissionLimit(Exception):
    """The tenant already has the maximum number of unsettled attempts."""


def _unsettled(tenant_id: UUID) -> Select:
    meta = Record.metering_detail
    return select(Record.id).where(
        Record.tenant_id == tenant_id,
        UNSETTLED_USAGE_FILTER,
        meta['source'].as_string() == 'platform',
        # Match billing_runtime._scope: JSON number 1, not the quoted string "1".
        cast(meta['billing_version'], String) == '1',
    ).limit(MAX_UNSETTLED)


async def reclaim_unsent(db: AsyncSession, limit: int, *, tenant_id: UUID | None = None) -> int:
    """Caller owns the transaction. Only reclaim attempts provably before the dispatch gate."""
    if not 1 <= limit <= 200:
        raise ValueError('invalid release batch')
    meta = Record.metering_detail
    proof = (
        Record.metering_state == 'pending', Record.status == 'pending',
        Record.call_status.is_(None), Record.call_completed_at.is_(None),
        Record.input_tokens.is_(None), Record.output_tokens.is_(None),
        Record.created_at < func.timezone('UTC', func.now()) - text("interval '1 minute'"),
        meta['source'].as_string() == 'platform', cast(meta['billing_version'], String) == '1',
        ~meta.op('?')('receipt'), ~meta.op('?')('settled_at'),
        or_(and_(meta['ledger_mode'].as_string() == 'awaiting_admission', ~meta.op('?')('dispatch_state')),
            and_(meta['ledger_mode'].as_string() == 'local', meta['dispatch_state'].as_string() == 'unsent')),
    )
    candidates = select(Record.id).where(*proof)
    if tenant_id is not None:
        candidates = candidates.where(Record.tenant_id == tenant_id)
    locked = candidates.order_by(Record.created_at, Record.id).limit(limit).with_for_update(skip_locked=True).cte()
    result = await db.execute(update(Record).where(Record.id == locked.c.id, *proof)
        .values(status='failed', metering_state='not_applicable', error_type='not_sent',
                metering_detail=meta.concat({'receipt': {'reason': 'not_sent'}}))
        .execution_options(synchronize_session=False))
    return result.rowcount if result is not None else 0


async def reserve(
    db: AsyncSession,
    binding: Binding,
    attempt: Attempt,
    *,
    capability: str,
) -> int:
    """返回含本次登记的在途数，0 表示未获登记权。准入确认前禁止出站。"""
    event = attempt.event
    authorized = (
        _authorized(event.tenant_id)
        .where(
            ModelChannel.id == binding.channel_id,
            ModelChannel.updated_at.is_not_distinct_from(binding.updated_at),
        )
        .with_for_update()
    )
    detail: dict[str, str | int] = {
        "source": "platform",
        "billing_version": 1,
        "ledger_mode": "awaiting_admission",
    }
    if attempt.workspace_id is not None:
        detail["workspace_id"] = str(attempt.workspace_id)
    values = event.model_dump(exclude={"ts_ms", "tenant_id", "channel_id"})
    started_at = (attempt.started_at or attempt.dispatch_at).replace(tzinfo=None)
    values.update(
        # 以本次核价能力写入，语音不扩展旧的调用统计事件协议。
        capability=capability,
        invocation_id=attempt.invocation_id,
        price_version_id=attempt.price_version_id,
        created_at=attempt.dispatch_at.replace(tzinfo=None),
        started_at=started_at,
        batch_index=attempt.batch_index,
        status="pending",
        metering_state="pending",
        metering_detail=detail,
        input_tokens=None,
        output_tokens=None,
    )
    table = Record.__table__
    error_type = sqlstate = None
    try:
        async with asyncio.timeout(3), db.begin():
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            await db.execute(text("SET LOCAL lock_timeout = '2s'"))
            # 先锁定该租户唯一平台渠道。下一条语句才看到等待期间其他副本提交的登记。
            if await db.scalar(authorized) is None:
                logger.warning(
                    "platform usage denied event=%s reason=binding changed", event.event_id
                )
                return 0
            await reclaim_unsent(db, MAX_UNSETTLED, tenant_id=event.tenant_id)
            occupied = await db.scalar(select(func.count()).select_from(_unsettled(event.tenant_id).subquery()))
            if occupied < MAX_UNSETTLED:
                detail['registration_count'] = occupied + 1
                statement = (insert(table).values(**values, tenant_id=event.tenant_id, channel_id=binding.channel_id)
                             .on_conflict_do_nothing(index_elements=['event_id']).returning(table.c.event_id))
                inserted = await db.scalar(statement)
                if inserted is None:
                    # Duplicate transport reads the original registration progress.
                    existing = await db.scalar(select(Record.metering_detail).where(
                        Record.tenant_id == event.tenant_id, Record.event_id == event.event_id))
                    if isinstance(existing, dict):
                        original = existing.get('registration_count')
                        if type(original) is not int or original < 1:
                            original = occupied + 1
                        return original
        # Commit reclaimed slots even when the remaining backlog still blocks admission.
        if occupied >= MAX_UNSETTLED:
            raise AdmissionLimit
        if inserted == event.event_id:
            return occupied + 1
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        await db.rollback()
        error_type = type(exc).__name__
        sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None)
    try:
        existing = await _read(db, event)
        reason = "duplicate or ambiguous commit" if existing is not None else "not inserted"
    except (SQLAlchemyError, OSError, TimeoutError):
        reason = "unknown commit"
    logger.warning(
        "platform usage denied event=%s reason=%s error=%s sqlstate=%s",
        event.event_id, reason, error_type, sqlstate,
    )
    return 0


async def authorize_dispatch(db: AsyncSession, attempt: Attempt, version: int, binding: Binding) -> bool:
    """绑定本次准入返回的账本版本，禁止把已释放的登记重新放行。"""
    event = attempt.event
    stmt = update(Record).where(
        Record.tenant_id == event.tenant_id, Record.event_id == event.event_id,
        Record.invocation_id == attempt.invocation_id, Record.channel_id == event.channel_id,
        Record.metering_state == 'pending',
        Record.metering_detail['ledger_mode'].as_string() == 'awaiting_admission',
        _authorized(event.tenant_id).where(
            ModelChannel.id == event.channel_id,
            ModelChannel.id == binding.channel_id,
            ModelChannel.updated_at.is_not_distinct_from(binding.updated_at),
        ).with_for_update(read=True).exists(),
    ).values(metering_detail=Record.metering_detail.concat(
        {'ledger_mode': 'local', 'cutover_version': version, 'dispatch_state': 'unsent'}
    )).returning(Record.id).execution_options(synchronize_session=False)
    async with asyncio.timeout(2), db.begin():
        return await db.scalar(stmt) is not None


async def begin_dispatch(db: AsyncSession, attempt: Attempt, version: int) -> bool:
    """Only a successful commit grants permission to send. Ambiguous commits never replay."""
    event = attempt.event
    meta = Record.metering_detail
    stmt = update(Record).where(
        Record.tenant_id == event.tenant_id, Record.event_id == event.event_id,
        Record.invocation_id == attempt.invocation_id, Record.channel_id == event.channel_id,
        Record.price_version_id == attempt.price_version_id, Record.metering_state == 'pending',
        Record.status == 'pending', Record.call_status.is_(None),
        meta['source'].as_string() == 'platform', meta['ledger_mode'].as_string() == 'local',
        meta['cutover_version'].as_string() == str(version), meta['dispatch_state'].as_string() == 'unsent',
    ).values(metering_detail=meta.concat({'dispatch_state': 'may_have_sent'}))
    async with asyncio.timeout(2), db.begin():
        result = await db.execute(stmt.execution_options(synchronize_session=False))
        return result.rowcount == 1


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
            Record.metering_detail["source"].as_string() == "platform",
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
            started_at=(attempt.started_at or attempt.dispatch_at).replace(tzinfo=None),
            batch_index=attempt.batch_index,
            metering_detail={"source": "probe", "receipt": receipt},
        )
        statement = (
            insert(Record)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[Record.event_id])
            .returning(Record.id)
        )
    elif receipt is not None:
        if receipt.get("reason") == "not_sent":
            # Never release a row that may already have been sent upstream.
            update_row = update_row.where(or_(
                Record.metering_detail['dispatch_state'].as_string().is_(None),
                Record.metering_detail['dispatch_state'].as_string() == 'unsent',
            ))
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
                if attempt.source == 'platform' and result.get('call_completed_at') is not None:
                    await publish_terminal(attempt.invocation_id)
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
