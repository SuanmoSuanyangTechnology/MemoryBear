"""Map 在途归属。领取和续租只锁状态行，回收和结算沿用库、文档、状态的顺序。"""

from datetime import timedelta
from uuid import uuid4

from sqlalchemy import func, or_, select, tuple_, update

from ...models.owned import Document, Knowledge, WikiDocumentState
from ...rag.wiki.config import WikiError, WikiSuperseded
from . import failures
from .common import as_uuid, lock_document, lock_knowledge, state_delivery

LEASE_SECONDS = 120
RENEW_SECONDS = 30
ACTIVE_STAGES = ("map_pending", "materials")


def _clock():
    return func.timezone("UTC", func.clock_timestamp())


def renewal_time():
    # 同一条 UPDATE 的所有行及子查询使用同一时刻，不额外往返 PG。
    return func.timezone("UTC", func.statement_timestamp())


def db_now(session):
    return session.scalar(select(_clock()))


def lease_end(now):
    return now + timedelta(seconds=LEASE_SECONDS)


def ensure_live(row, now):
    if row.lease_until is None or row.lease_until <= now:
        raise WikiSuperseded("WIKI_LEASE_LOST", retryable=False)


def _candidates():
    state = WikiDocumentState
    return (
        select(state)
        .join(Document, Document.id == state.document_id)
        .join(Knowledge, Knowledge.id == state.kb_id)
        .where(
            Knowledge.status != 2,
            Document.kb_id == state.kb_id,
            Document.run != 2,
            or_(Document.status == 1, state.operation == "retract"),
            or_(state.source_ready.is_(True), state.operation == "retract"),
            state.stage.in_(ACTIVE_STAGES),
            state.task_id.is_not(None),
        )
    )


def eligible(now):
    state = WikiDocumentState
    return _candidates().where(
        state.stage == "map_pending",
        state.status.in_(("pending", "retry_wait")),
        state.batch_id.is_(None),
        # 明确结算失败的轮次只能由显式重试重新受理。同库其他唤醒也要遵守此条件。
        or_(
            state.error_code.is_distinct_from("WIKI_DISPATCH_FAILED"),
            state.error_stage == "dispatch_pending",
            Document.run == 1,
        ),
        or_(state.next_retry_at.is_(None), state.next_retry_at <= now),
    )


def assign(rows, now):
    batch_id = uuid4()
    docs = []
    for row in rows:
        row.batch_id, row.claimed_at = batch_id, now
        row.lease_until, row.next_retry_at = lease_end(now), None
        docs.append({**state_delivery(row), "batch_id": str(batch_id)})
    return docs


def claim(session, kb_id, limit, chunk_limit=None):
    state = WikiDocumentState
    now = db_now(session)
    candidates = session.execute(
        eligible(now)
        .add_columns(Document.chunk_num)
        .where(state.kb_id == as_uuid(kb_id))
        .order_by(state.updated_at, state.document_id)
        .limit(limit)
        .with_for_update(of=state, skip_locked=True)
    )
    return assign(batch_prefix(candidates, limit, chunk_limit), now)


def batch_prefix(candidates, limit, chunk_limit):
    """在线领取和定向恢复共用的有序前缀。单篇超大文档独占一批。"""
    selected, chunks = [], 0
    for item, count in candidates:
        size = max(0, count or 0)
        if len(selected) >= limit or (selected and chunk_limit and chunks + size > chunk_limit):
            break
        selected.append(item)
        chunks += size
    return selected


def pending(session, kb_id):
    return (
        session.scalar(
            eligible(db_now(session))
            .where(WikiDocumentState.kb_id == as_uuid(kb_id))
            .with_only_columns(WikiDocumentState.document_id)
            .limit(1)
            .with_for_update(of=WikiDocumentState, skip_locked=True)
        )
        is not None
    )


def next_retry(session, kb_id):
    """巡检关闭时，为尚未到期的失败项保留旧式延迟唤醒。"""
    state = WikiDocumentState
    now = db_now(session)
    due = session.scalar(
        _candidates()
        .where(
            state.kb_id == as_uuid(kb_id),
            state.status == "retry_wait",
            state.batch_id.is_(None),
            state.next_retry_at.is_not(None),
        )
        .with_only_columns(func.min(state.next_retry_at))
    )
    if due is not None:
        return max(0, (due - now).total_seconds())
    return None


def renew(session, docs):
    if not docs:
        return 0
    state = WikiDocumentState
    now = renewal_time()
    # 不能恢复已过期、已取消或已经归属下一批的执行权。
    ids = [
        (as_uuid(d["document_id"]), d["task_id"], d["requested_version"], d["operation"])
        for d in docs
    ]
    owned = (
        select(state.document_id)
        .where(
            state.kb_id == as_uuid(docs[0]["kb_id"]),
            state.batch_id == as_uuid(docs[0]["batch_id"]),
            state.stage.in_(ACTIVE_STAGES),
            state.status.in_(("pending", "running", "retry_wait")),
            state.lease_until > now,
            tuple_(state.document_id, state.task_id, state.requested_version, state.operation).in_(
                ids
            ),
        )
        .order_by(state.document_id)
        .with_for_update(skip_locked=True)
    )
    return session.execute(
        update(state)
        .where(state.document_id.in_(owned))
        .values(lease_until=lease_end(now), updated_at=state.updated_at)
        .execution_options(synchronize_session=False)
    ).rowcount


def _same_round(document, row, doc):
    return (
        row is not None
        and document.run != 2
        and row.stage in ACTIVE_STAGES
        and row.status in {"pending", "running", "retry_wait"}
        and (row.operation == "retract" or (row.source_ready and document.status == 1))
        and str(row.kb_id) == doc["kb_id"]
        and str(row.document_id) == doc["document_id"]
        and str(row.batch_id) == doc["batch_id"]
        and row.task_id == doc["task_id"]
        and row.requested_version == doc["requested_version"]
        and row.operation == doc["operation"]
    )


def owned_round(session, doc):
    lock_knowledge(session, doc["kb_id"])
    document, row = lock_document(session, doc["kb_id"], doc["document_id"])
    return require_owned(session, document, row, doc)


def require_owned(session, document, row, doc):
    if document is None or not _same_round(document, row, doc):
        raise WikiSuperseded("WIKI_TASK_SUPERSEDED", retryable=False)
    ensure_live(row, db_now(session))
    return row


def release(row):
    row.batch_id = row.claimed_at = row.lease_until = row.next_retry_at = None


def expire(session, doc, settings):
    """仅回收本次扫描看到且仍然过期的那一次领取。旧版本无期限的记录不进入此处。"""
    lock_knowledge(session, doc["kb_id"])
    document, row = lock_document(session, doc["kb_id"], doc["document_id"])
    if not _same_round(document, row, doc):
        return False
    if row.lease_until is None or row.lease_until > db_now(session):
        return False
    row.worker_loss_count += 1
    if row.worker_loss_count >= settings.kb_wiki_failure_attempts:
        # map_failure 会重新读取状态行。先刷新计数，终态结算和解除仍在同一事务。
        session.flush()
        failures.map_failure(
            session,
            doc,
            WikiError("WIKI_WORKER_LOSS_EXHAUSTED", retryable=False),
            settings,
        )
        release(row)
        return False
    release(row)
    row.error_code, row.error_stage = "WIKI_LEASE_LOST", row.stage
    row.status, row.stage = "retry_wait", "map_pending"
    return True


def due_work(session, settings, after, limit):
    state = WikiDocumentState
    now = db_now(session)
    expired = _candidates().where(
        state.batch_id.is_not(None),
        state.lease_until <= now,
        state.status.in_(("running", "pending", "retry_wait")),
    )
    # 已确认的触发可能丢失。未确认的记录先给正常发布留出时间。
    ready = eligible(now).where(
        or_(
            state.publish_confirmed.is_(True),
            state.status == "retry_wait",
            state.updated_at <= now - timedelta(seconds=LEASE_SECONDS),
        )
    )
    if "*" not in settings.wiki_scan_kbs:
        allowed = state.kb_id.in_(list(settings.wiki_scan_kbs))
        expired, ready = expired.where(allowed), ready.where(allowed)
    stale = session.scalars(expired.order_by(state.lease_until, state.document_id).limit(limit))
    docs = [{**state_delivery(row), "batch_id": str(row.batch_id)} for row in stale]
    if after is not None:
        ready = ready.where(state.kb_id > after)
    keys = list(
        session.scalars(
            ready.with_only_columns(state.kb_id).distinct().order_by(state.kb_id).limit(limit)
        )
    )
    return docs, keys
