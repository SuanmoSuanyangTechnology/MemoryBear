"""由 PG 仲裁问答任务的投递、执行、接管和提交。消息只携带任务 ID。"""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import case, select, update

from ..models.owned import QAJob
from ..utils.datetime_utils import utcnow_naive

LEASE_SECONDS = 120
REDELIVER_SECONDS = 30
SWEEP_LIMIT = 100


class LostLease(Exception):
    """重复消息或执行者已被接管，当前事务必须回滚。"""


@dataclass(frozen=True)
class QAClaim:
    id: UUID
    kb_id: UUID
    actor_id: UUID
    kind: str
    args: dict
    progress: dict
    token: UUID
    attempts: int


def due(session):
    now = utcnow_naive()
    # 条件更新后即提交。投递失败、队列丢失或进程退出都能被下一轮找回。
    ids = select(QAJob.id).where(QAJob.next_at <= now).order_by(QAJob.next_at).limit(SWEEP_LIMIT)
    return list(
        session.scalars(
            update(QAJob)
            .where(QAJob.id.in_(ids), QAJob.next_at <= now)
            .values(
                next_at=now + timedelta(seconds=REDELIVER_SECONDS),
                status="pending",
                lease_token=None,
                kind=case((QAJob.kind == "preview", "cleanup"), else_=QAJob.kind),
            )
            .returning(QAJob.id)
            .execution_options(synchronize_session=False)
        )
    )


async def claim(runtime, identity):
    token = uuid4()
    async with runtime.database.async_session() as db, db.begin():
        task = await db.scalar(
            update(QAJob)
            .where(QAJob.id == identity, QAJob.kind != "preview", QAJob.status == "pending")
            .values(
                status="running",
                lease_token=token,
                attempts=QAJob.attempts + 1,
                next_at=utcnow_naive() + timedelta(seconds=LEASE_SECONDS),
            )
            .returning(QAJob)
        )
        if not task:
            return None
        return QAClaim(
            task.id,
            task.kb_id,
            task.actor_id,
            task.kind,
            task.args,
            task.progress,
            token,
            task.attempts,
        )


async def record(db, job, **changes):
    now = utcnow_naive()
    if changes.get("status") in {"succeeded", "partially_succeeded", "failed"}:
        changes.update(lease_token=None, next_at=None)
    else:
        changes.setdefault("next_at", now + timedelta(seconds=LEASE_SECONDS))
    saved = await db.scalar(
        update(QAJob)
        .where(
            QAJob.id == job.id,
            QAJob.status == "running",
            QAJob.lease_token == job.token,
            QAJob.next_at > now,
        )
        .values(**changes)
        .returning(QAJob.id)
    )
    if saved is None:
        raise LostLease
