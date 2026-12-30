"""页面投递归属与新素材交接，所有写入使用既有知识库锁序。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import delete, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.owned import Knowledge
from ...models.owned.wiki import WikiDocumentPageTask, WikiPage, WikiReduceDelivery
from ...rag.wiki.config import TERMINAL_TASK_STATUSES, WikiError, WikiSuperseded
from ...utils.datetime_utils import to_iso_z
from . import claims, failures, pages
from .common import as_uuid, lock_knowledge


def _message(row):
    return {
        key: str(getattr(row, key)) for key in ("kb_id", "page_id", "delivery_id", "attempt_id")
    }


def _new_turn(session, row, now=None):
    row.delivery_id, row.attempt_id = uuid4(), uuid4()
    row.status = "queued"
    row.cas_used = row.compact_used = row.attempts = 0
    row.deadline_at = row.lease_until = row.claimed_revision = None
    # 页面交接与素材同事务落库。未能发出通知时，巡检按原身份补发。
    row.next_retry_at = claims.lease_end(now or claims.db_now(session))
    return _message(row)


async def clear_deliveries_for_knowledge(db: AsyncSession, kb_id: UUID) -> None:
    """调用方持有知识库行锁，在同一事务清理该库投递。"""
    await db.execute(delete(WikiReduceDelivery).where(WikiReduceDelivery.kb_id == kb_id))


def register(session, kb_id, page_ids):
    if not page_ids:
        return []
    knowledge, scope = lock_knowledge(session, kb_id, allow_deleted=True)
    if knowledge.status == 2:
        return []
    messages = []
    now = claims.db_now(session)
    for page_id in sorted(set(page_ids), key=str):
        row = session.get(WikiReduceDelivery, as_uuid(page_id))
        if row is None:
            row = WikiReduceDelivery(**scope, page_id=as_uuid(page_id), input_revision=1)
            session.add(row)
            messages.append(_new_turn(session, row, now))
        else:
            row.input_revision += 1
            # 尚未开始的首投可合并；退避中或已补发的尝试有自己的期限，不能让新输入继承。
            if row.status == "retry_wait" or (
                row.status == "queued" and (
                    row.claimed_revision is not None or row.attempts or row.deadline_at is not None
                    or row.next_retry_at is None
                )
            ):
                messages.append(_new_turn(session, row, now))
    session.flush()
    return messages


def _delivery(session, message, statuses, *, lock, expired=False):
    row = session.get(
        WikiReduceDelivery, as_uuid(message["page_id"]),
        with_for_update=lock, populate_existing=True,
    )
    if row is None or _message(row) != message or row.status not in statuses:
        raise WikiSuperseded("WIKI_DELIVERY_SUPERSEDED", retryable=False)
    if row.status == "running" and not expired:
        claims.ensure_live(row, claims.db_now(session))
    return row


def _owned(session, message, statuses):
    """只写投递的短事务。业务事务在库锁下先读，完成文档和页面加锁后再锁投递。"""
    lock_knowledge(session, message["kb_id"])
    return _delivery(session, message, statuses, lock=True)


def _check_due(row, now):
    if row.status == "retry_wait" and row.next_retry_at and row.next_retry_at > now:
        raise WikiSuperseded("WIKI_DELIVERY_SUPERSEDED", retryable=False)


def _execution_deadline(row: WikiReduceDelivery, now: datetime) -> datetime | None:
    """等待中的投递用 deadline_at - updated_at 保存剩余执行时间。"""
    if (
        row.deadline_at is None or row.status == "running"
        or row.claimed_revision is None or row.updated_at >= row.deadline_at
    ):
        # 旧版无领取记录、执行中或已经耗尽的轮次不能补时。
        return row.deadline_at
    return row.deadline_at + max(now - row.updated_at, timedelta(0))


def _pause_execution(row: WikiReduceDelivery, now: datetime) -> None:
    # 等锁或巡检补发会再次更新 updated_at，先结转等待时间。入队确认不动这两个字段。
    row.deadline_at = _execution_deadline(row, now)
    row.updated_at = now


@dataclass
class ClaimReceipt:
    # 在事务提交前记录本次尝试的初始租期，仅供提交回执丢失时原消息重试核对。
    lease: str | None = None


class ClaimExpired(WikiSuperseded):
    """领取已经提交但原租期已过，只允许经正常回收换代。"""


def claim(session, message, seconds, receipt=None):
    lock_knowledge(session, message["kb_id"])
    row = _delivery(session, message, {"queued", "retry_wait", "running"}, lock=True, expired=True)
    now = claims.db_now(session)
    if row.status == "running":
        if (
            not receipt or not receipt.lease or receipt.lease != to_iso_z(row.lease_until)
            or row.claimed_revision is None
        ):
            raise WikiSuperseded("WIKI_DELIVERY_SUPERSEDED", retryable=False)
        if row.lease_until <= now:
            raise ClaimExpired("WIKI_LEASE_LOST", retryable=False)
        return row.claimed_revision, row.deadline_at
    _check_due(row, now)
    row.deadline_at = _execution_deadline(row, now) or now + timedelta(seconds=seconds)
    row.status, row.attempts = "running", row.attempts + 1
    row.lease_until, row.next_retry_at = claims.lease_end(now), None
    row.claimed_revision = row.input_revision
    if receipt is not None:
        receipt.lease = to_iso_z(row.lease_until)
    return row.input_revision, row.deadline_at


def _changed(row):
    return row.claimed_revision is not None and row.input_revision != row.claimed_revision


def _running(session, message):
    row = _delivery(session, message, {"running"}, lock=False)
    if _changed(row):
        raise WikiSuperseded("WIKI_INPUT_CHANGED", retryable=False)
    return row


def read_attempt(session, message):
    lock_knowledge(session, message["kb_id"])
    _running(session, message)
    snapshot = pages.load_reduce(session, message["kb_id"], message["page_id"])
    session.flush()
    row = _delivery(session, message, {"running"}, lock=True)
    return row.input_revision, snapshot


def spend_compaction(session, message, limit):
    row = _owned(session, message, {"running"})
    if claims.db_now(session) >= row.deadline_at:
        raise WikiError("WIKI_PAGE_TIME_EXHAUSTED", retryable=False)
    if row.compact_used >= limit:
        raise WikiError("WIKI_PAGE_BUDGET_EXHAUSTED", retryable=False)
    row.compact_used += 1


def retry_cas(session, message, limit):
    row = _owned(session, message, {"running"})
    if row.cas_used >= limit or claims.db_now(session) >= row.deadline_at:
        return False
    row.cas_used += 1
    return True


def _finish(session, row, seen):
    if row.input_revision > seen:
        return _new_turn(session, row)
    session.delete(row)
    return None


def commit(session, message, seen, snapshot, result):
    lock_knowledge(session, message["kb_id"])
    row = _running(session, message)
    if claims.db_now(session) >= row.deadline_at:
        raise WikiError("WIKI_PAGE_TIME_EXHAUSTED", retryable=False)
    published = pages.commit_reduce(session, snapshot, result) if snapshot is not None else None
    session.flush()
    current = _delivery(session, message, {"running"}, lock=True)
    if claims.db_now(session) >= current.deadline_at:
        raise WikiError("WIKI_PAGE_TIME_EXHAUSTED", retryable=False)
    return published, _finish(session, current, seen)


def _terminal(session, message, row, snapshot, error, settings, *, expired=False):
    """调用方已持有库锁。文档、状态、页面和子任务结算后再锁投递，复核失败整笔回滚。"""
    seen, status = row.input_revision, row.status
    page = session.get(WikiPage, row.page_id, populate_existing=True)
    cleanup = page is not None and page.status == "cleanup_pending"
    failures.page_failure(
        session, row.kb_id, row.page_id, error, settings, snapshot=snapshot, terminal=True
    )
    if cleanup:
        # 最后一个来源被删除后可能没有活动子任务。保留错误和清理资格供人工重调度。
        page.status = "cleanup_pending"
    session.flush()
    current = _delivery(session, message, {status}, lock=True, expired=expired)
    if expired and (current.lease_until is None or current.lease_until > claims.db_now(session)):
        raise WikiSuperseded("WIKI_DELIVERY_SUPERSEDED", retryable=False)
    return _finish(session, current, seen)


def _retry(row, now, settings):
    _pause_execution(row, now)
    # 只有已实际执行过的尝试才换代。单纯等锁保留身份，提交回执丢失也能用原消息续接。
    if row.status == "running":
        row.attempt_id = uuid4()
    row.status = "retry_wait"
    row.lease_until = None
    row.next_retry_at = now + timedelta(seconds=settings.kb_wiki_retry_delay_seconds)
    return _message(row), settings.kb_wiki_retry_delay_seconds


def fail(session, message, seen, snapshot, error, settings):
    lock_knowledge(session, message["kb_id"])
    row = _delivery(session, message, {"running"}, lock=False)
    # 旧输入失败也必须优先交接新版，不能重试旧稿或结算新参与者。
    if row.input_revision > seen or _changed(row):
        current = _delivery(session, message, {"running"}, lock=True)
        return _new_turn(session, current), 0
    now = claims.db_now(session)
    if (
        error.retryable and row.attempts < settings.kb_wiki_failure_attempts
        and now < row.deadline_at
    ):
        return _retry(_delivery(session, message, {"running"}, lock=True), now, settings)
    return _terminal(session, message, row, snapshot, error, settings), 0


def defer_lock(session, message, error, settings):
    """没有取得页面租约就没有执行尝试。锁竞争单独计时和计数。"""
    lock_knowledge(session, message["kb_id"])
    statuses = {"queued", "retry_wait"}
    row = _delivery(session, message, statuses, lock=False)
    now = claims.db_now(session)
    _check_due(row, now)
    # 仅在库锁下预读，超限时先由 page_failure 锁文档和状态。
    page = session.get(WikiPage, row.page_id, populate_existing=True)
    if page is None:
        raise WikiSuperseded("WIKI_PAGE_REMOVED", retryable=False)
    started = (page.defer_started_at if page.defer_count else None) or now
    elapsed = (now - started).total_seconds()
    deadline = _execution_deadline(row, now)
    if (
        page.defer_count + 1 >= settings.kb_wiki_defer_attempts
        or elapsed >= settings.kb_wiki_wait_timeout_seconds
        or (deadline is not None and now >= deadline)
    ):
        return _terminal(session, message, row, None, error, settings), 0
    page = session.get(WikiPage, row.page_id, with_for_update=True, populate_existing=True)
    page.defer_started_at = started
    page.defer_count += 1
    session.flush()
    current = _delivery(session, message, statuses, lock=True)
    current.claimed_revision = current.input_revision
    return _retry(current, now, settings)


def manual_rerun(session, kb_id, page_id):
    """调用方持页面租约；只恢复这一个页面。"""
    _, scope = lock_knowledge(session, kb_id)
    page = session.scalar(
        select(WikiPage).where(WikiPage.kb_id == scope["kb_id"], WikiPage.id == as_uuid(page_id))
    )
    if page is None:
        return None
    pending = session.scalar(
        select(WikiDocumentPageTask.subtask_id)
        .where(
            WikiDocumentPageTask.kb_id == page.kb_id,
            WikiDocumentPageTask.page_id == page.id,
            WikiDocumentPageTask.status.not_in(TERMINAL_TASK_STATUSES),
        )
        .limit(1)
    )
    if not pending and page.status != "cleanup_pending":
        return None
    row = session.get(WikiReduceDelivery, page.id, with_for_update=True)
    if row is None:
        return register(session, kb_id, [page.id])[0]
    if row.status in {"queued", "retry_wait"}:
        return _message(row)
    return _new_turn(session, row)


def renew(session, message):
    row = WikiReduceDelivery
    now = claims.renewal_time()
    owned = (
        select(row.page_id).where(
            row.kb_id == as_uuid(message["kb_id"]), row.page_id == as_uuid(message["page_id"]),
            row.attempt_id == as_uuid(message["attempt_id"]),
            row.delivery_id == as_uuid(message["delivery_id"]),
            row.status == "running", row.lease_until > now, row.deadline_at > now,
        ).with_for_update(skip_locked=True)
    )
    return session.execute(
        update(row).where(row.page_id.in_(owned))
        .values(
            # 超过业务期限不能发布，保留最多一次心跳间隔用于失败结算。
            lease_until=func.least(
                claims.lease_end(now), row.deadline_at + timedelta(seconds=claims.RENEW_SECONDS)
            ),
            updated_at=row.updated_at,
        )
        .execution_options(synchronize_session=False)
    ).rowcount


def superseded(session, message):
    """删除来源会让旧快照失效。只允许仍属于自己的投递交接新修订。"""
    row = _owned(session, message, {"running"})
    if row.claimed_revision is not None and row.input_revision > row.claimed_revision:
        return _new_turn(session, row)
    return None


def due_pages(session, settings, limit):
    row = WikiReduceDelivery
    now = claims.db_now(session)
    query = (
        select(row).join(Knowledge, Knowledge.id == row.kb_id)
        .where(Knowledge.status != 2, or_(
            (row.status == "running") & (row.lease_until <= now),
            (row.status.in_(("queued", "retry_wait"))) & (row.next_retry_at <= now),
        ))
        .order_by(row.lease_until, row.next_retry_at, row.page_id).limit(limit)
    )
    if "*" not in settings.wiki_scan_kbs:
        query = query.where(row.kb_id.in_(list(settings.wiki_scan_kbs)))
    return [(_message(r), r.status) for r in session.scalars(query)]


def recover(session, message, status, settings):
    """重查到期时间与尝试 ID，保证并行巡检只一次取得补发资格。"""
    lock_knowledge(session, message["kb_id"])
    row = _delivery(session, message, {status}, lock=False, expired=True)
    now = claims.db_now(session)
    if status == "running":
        if row.lease_until is None or row.lease_until > now:
            raise WikiSuperseded("WIKI_DELIVERY_SUPERSEDED", retryable=False)
        if _changed(row):
            current = _delivery(session, message, {status}, lock=True, expired=True)
            return _new_turn(session, current)
        if row.attempts >= settings.kb_wiki_failure_attempts or row.deadline_at <= now:
            return _terminal(
                session, message, row, None,
                WikiError("WIKI_WORKER_LOSS_EXHAUSTED", retryable=False), settings, expired=True,
            )
        # 运行中失联仍消耗执行时间，决定接管后才暂停计时。
        page = session.get(WikiPage, row.page_id, with_for_update=True, populate_existing=True)
        row = _delivery(session, message, {status}, lock=True, expired=True)
        if row.lease_until is None or row.lease_until > now:
            raise WikiSuperseded("WIKI_DELIVERY_SUPERSEDED", retryable=False)
        if page is not None:
            page.failure_attempt += 1
        return resume_attempt(row, now)

    row = _delivery(session, message, {status}, lock=True)
    if row.next_retry_at is None or row.next_retry_at > now:
        return None
    if _changed(row):
        return _new_turn(session, row, now)
    _pause_execution(row, now)
    row.status = "queued"
    # 保留一个短通知窗口，防止并发巡检重复发送；成功后 confirm_sent 延长复查时间。
    row.next_retry_at = now + timedelta(seconds=min(claims.RENEW_SECONDS, claims.LEASE_SECONDS))
    return _message(row)


def resume_attempt(row, now):
    """保留同一业务轮次的全部预算，只撤销旧尝试的写入权。"""
    _pause_execution(row, now)
    row.attempt_id = uuid4()
    row.lease_until = None
    row.status = "queued"
    row.next_retry_at = claims.lease_end(now)
    row.claimed_revision = row.input_revision
    return _message(row)


def confirm_sent(session, messages):
    """成功入队不代表领取成功。最多一个租期后按同一尝试复查。"""
    if not messages:
        return
    row = WikiReduceDelivery
    identities = [
        tuple(as_uuid(m[key]) for key in ("kb_id", "page_id", "delivery_id", "attempt_id"))
        for m in messages
    ]
    # 只更新本次确认的身份。被消费者锁住的行保留较早的复查期限即可。
    pending = (
        select(row.page_id).where(
            tuple_(row.kb_id, row.page_id, row.delivery_id, row.attempt_id).in_(identities),
            row.status == "queued",
        ).order_by(row.page_id).with_for_update(skip_locked=True)
    )
    session.execute(
        update(row).where(row.page_id.in_(pending))
        .values(next_retry_at=claims.lease_end(claims.db_now(session)),
                updated_at=row.updated_at)
        .execution_options(synchronize_session=False)
    )
