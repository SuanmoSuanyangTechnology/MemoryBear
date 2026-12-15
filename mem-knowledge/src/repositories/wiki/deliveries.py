"""页面投递归属与新素材交接，所有写入使用既有知识库锁序。"""

from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import delete, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...models.owned import Knowledge
from ...models.owned.wiki import WikiDocumentPageTask, WikiPage, WikiReduceDelivery
from ...rag.wiki.config import TERMINAL_TASK_STATUSES, WikiError, WikiSuperseded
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
    session.flush()
    return messages


def _owned(session, message, statuses, *, expired=False):
    lock_knowledge(session, message["kb_id"])
    row = session.get(WikiReduceDelivery, as_uuid(message["page_id"]), with_for_update=True)
    if row is None or _message(row) != message or row.status not in statuses:
        raise WikiSuperseded("WIKI_DELIVERY_SUPERSEDED", retryable=False)
    if row.status == "running" and not expired:
        claims.ensure_live(row, claims.db_now(session))
    return row


def claim(session, message, seconds):
    row = _owned(session, message, {"queued", "retry_wait"})
    now = claims.db_now(session)
    if row.status == "retry_wait" and row.next_retry_at and row.next_retry_at > now:
        raise WikiSuperseded("WIKI_DELIVERY_SUPERSEDED", retryable=False)
    row.status, row.attempts = "running", row.attempts + 1
    row.lease_until, row.next_retry_at = claims.lease_end(now), None
    row.claimed_revision = row.input_revision
    if row.deadline_at is None:
        row.deadline_at = now + timedelta(seconds=seconds)
    return row.input_revision, row.deadline_at


def read_attempt(session, message):
    row = _owned(session, message, {"running"})
    row.claimed_revision = row.input_revision
    return row.input_revision, pages.load_reduce(session, message["kb_id"], message["page_id"])


def spend_compaction(session, message, limit):
    row = _owned(session, message, {"running"})
    if row.compact_used >= limit or claims.db_now(session) >= row.deadline_at:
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
    row = _owned(session, message, {"running"})
    if claims.db_now(session) >= row.deadline_at:
        raise WikiError("WIKI_PAGE_TIME_EXHAUSTED", retryable=False)
    published = pages.commit_reduce(session, snapshot, result) if snapshot is not None else None
    claims.ensure_live(row, claims.db_now(session))
    return published, _finish(session, row, seen)


def fail(session, message, seen, snapshot, error, settings):
    row = _owned(session, message, {"running"})
    now = claims.db_now(session)
    return _record_failure(session, row, seen, snapshot, error, settings, now)


def _record_failure(session, row, seen, snapshot, error, settings, now):
    retry = (
        error.retryable
        and row.attempts < settings.kb_wiki_failure_attempts
        and now < row.deadline_at
    )
    if retry:
        row.status, row.attempt_id = "retry_wait", uuid4()
        row.lease_until = row.claimed_revision = None
        row.next_retry_at = now + timedelta(seconds=settings.kb_wiki_retry_delay_seconds)
        return _message(row), settings.kb_wiki_retry_delay_seconds
    page = session.get(WikiPage, row.page_id)
    cleanup = page is not None and page.status == "cleanup_pending"
    if row.input_revision > seen and snapshot is None:
        # 首次读取前已有新素材，交给后继统一结算。
        snapshot = {"participants": []}
    failures.page_failure(
        session, row.kb_id, row.page_id, error, settings, snapshot=snapshot, terminal=True
    )
    if cleanup:
        page.status = "cleanup_pending"
    return _finish(session, row, seen), 0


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
    now = claims.db_now(session)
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
        .values(lease_until=claims.lease_end(now), updated_at=row.updated_at)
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
    if "*" not in settings.kb_wiki_batch_kbs:
        query = query.where(row.kb_id.in_(list(settings.kb_wiki_batch_kbs)))
    return [(_message(r), r.status) for r in session.scalars(query)]


def recover(session, message, status, settings):
    """重查到期时间与尝试 ID，保证并行巡检只一次取得补发资格。"""
    row = _owned(session, message, {status}, expired=True)
    now = claims.db_now(session)
    if status == "running":
        if row.lease_until is None or row.lease_until > now:
            return None
        if row.claimed_revision is not None and row.input_revision > row.claimed_revision:
            return _new_turn(session, row)
        error = WikiError("WIKI_WORKER_LOSS_EXHAUSTED")
        # 保留已消耗的执行次数、截止时间及重写预算，超限走正常失败结算。
        if row.attempts >= settings.kb_wiki_failure_attempts or row.deadline_at <= now:
            return _record_failure(
                session, row, row.input_revision, None, error, settings, now,
            )[0]
        row.attempt_id = uuid4()
        row.lease_until = row.claimed_revision = None
    elif row.next_retry_at is None or row.next_retry_at > now:
        return None
    row.status = "queued"
    row.next_retry_at = claims.lease_end(now)
    return _message(row)


def confirm_sent(session, messages):
    """合并确认，不改运行中的尝试。已发消息长时间未被领取才再次检查。"""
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
        .values(next_retry_at=claims.db_now(session) + timedelta(hours=1),
                updated_at=row.updated_at)
        .execution_options(synchronize_session=False)
    )
