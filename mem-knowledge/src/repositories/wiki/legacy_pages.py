"""只读盘点历史无租期的页面投递。仅允许显式接管指定库内的一条旧尝试。"""

from datetime import timedelta

from sqlalchemy import func, select

from ...models.owned import Knowledge, WikiPage
from ...models.owned.wiki import WikiReduceDelivery
from ...models.references import Workspace
from ...rag.wiki.config import WikiError, fingerprint
from ...utils.datetime_utils import to_iso_z
from . import claims, deliveries
from .common import lock_knowledge


def _scope(session, scope, database):
    if session.scalar(select(func.current_database())) != database:
        raise WikiError("WIKI_REPAIR_DATABASE_MISMATCH", retryable=False)
    knowledge = session.scalar(
        select(Knowledge)
        .join(Workspace, Workspace.id == Knowledge.workspace_id)
        .where(
            Knowledge.id == scope["kb_id"],
            Knowledge.workspace_id == scope["workspace_id"],
            Workspace.tenant_id == scope["tenant_id"],
            Workspace.is_active.is_(True),
            Knowledge.status == 1,
        )
    )
    if knowledge is None or knowledge.is_folder:
        raise WikiError("WIKI_REPAIR_SCOPE_MISMATCH", retryable=False)


def _legacy(scope):
    row = WikiReduceDelivery
    return select(row).where(
        *(getattr(row, key) == value for key, value in scope.items()),
        row.status.in_(("running", "queued", "retry_wait")),
        row.lease_until.is_(None),
        row.next_retry_at.is_(None),
        row.claimed_revision.is_(None),
    )


def _entry(row, settings, now):
    quiet = max(3600, settings.kb_task_time_limit_seconds, settings.kb_wiki_page_seconds)
    data = {
        **deliveries._message(row),
        "status": row.status,
        "revision": row.input_revision,
        "attempts": row.attempts,
        "cas_used": row.cas_used,
        "compact_used": row.compact_used,
        "updated_at": to_iso_z(row.updated_at),
        "deadline_at": to_iso_z(row.deadline_at),
        "restart_required": (
            row.attempts >= settings.kb_wiki_failure_attempts
            or (row.deadline_at is not None and row.deadline_at <= now)
        ),
    }
    if row.updated_at > now - timedelta(seconds=quiet + claims.LEASE_SECONDS):
        return {**data, "result": "recent_activity"}
    digest = fingerprint(
        {
            **data,
            "database": settings.db_name,
            "tenant_id": str(row.tenant_id),
            "workspace_id": str(row.workspace_id),
        }
    )
    return {**data, "result": "candidate", "apply_digest": digest}


def preview(session, scope, settings, page_id=None, after=None, limit=100):
    _scope(session, scope, settings.db_name)
    query = _legacy(scope)
    if page_id is not None:
        query = query.where(WikiReduceDelivery.page_id == page_id)
    if after is not None:
        query = query.where(WikiReduceDelivery.page_id > after)
    now = claims.db_now(session)
    rows = session.scalars(query.order_by(WikiReduceDelivery.page_id).limit(limit))
    return [_entry(row, settings, now) for row in rows]


def takeover(session, scope, settings, page_id, digest, restart_exhausted):
    """调用方已独占 Redis 页面租约。先锁库、页面，再锁投递并按当前数据库时间复核。"""
    lock_knowledge(session, scope["kb_id"], expected_scope=scope)
    _scope(session, scope, settings.db_name)
    page = session.scalar(
        select(WikiPage)
        .where(
            WikiPage.id == page_id,
            WikiPage.kb_id == scope["kb_id"],
        )
        .with_for_update()
    )
    row = session.scalar(
        _legacy(scope).where(WikiReduceDelivery.page_id == page_id).with_for_update()
    )
    if row is None or page is None:
        raise WikiError("WIKI_REPAIR_SELECTION_CHANGED", retryable=False)
    now = claims.db_now(session)
    current = _entry(row, settings, now)
    if not digest or current.get("apply_digest") != digest:
        raise WikiError("WIKI_REPAIR_PREVIEW_CHANGED", retryable=False)
    if current["restart_required"]:
        if not restart_exhausted:
            raise WikiError("WIKI_REPAIR_RESTART_REQUIRED", retryable=False)
        # 人工明确要求为已耗尽的旧尝试另起一轮，常规巡检不会走到此处。
        return deliveries._new_turn(session, row, now)
    return deliveries.resume_attempt(row, now)
