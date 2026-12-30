"""Synchronous PostgreSQL state of the re-embed job tables.

Port of the API's ``memory_reembed_service`` persistence/state-machine SQL:
job snapshots, guarded fan-out checks, per-user CAS transitions, job counter
derivation and terminal finalization. Every statement mirrors the API's
transaction boundaries so both implementations can safely operate on the same
rows during rollout.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from itertools import islice
from uuid import UUID

from sqlalchemy import and_, case, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from src.application.ports.reembed import (
    ActiveReembedJob,
    MarkFailedContext,
    ReembedFinalizeOutcome,
    ReembedJobSnapshot,
    ReembedJobStore,
    ReembedJobUserRow,
    ReembedWorkspaceMissingError,
)
from src.domain.reembed.policies import (
    ACTIVE_JOB_STATUSES,
    ReembedJobStatus,
    ReembedUserStatus,
)
from src.domain.shared.clock import utc_now_naive
from src.models import (
    EndUser,
    MemoryReembedJob,
    MemoryReembedJobUser,
    Workspace,
)

logger = logging.getLogger(__name__)

# A single multi-row INSERT statement is limited to 65535 bind parameters by
# the PostgreSQL protocol. Each job-user row contributes ~10 parameters, so
# keep each batch far below that limit while staying in one transaction.
_ENSURE_JOB_USERS_BATCH_SIZE = 1000


def _as_uuid(value: object) -> UUID | None:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None


class PostgresReembedJobStore(ReembedJobStore):
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    # ------------------------------------------------------------------ reads

    def snapshot(self, job_id: str) -> ReembedJobSnapshot | None:
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return None
        with self._sessions.begin() as session:
            job = (
                session.execute(
                    select(MemoryReembedJob).where(MemoryReembedJob.id == job_uuid)
                )
                .scalars()
                .first()
            )
            if job is None:
                return None
            storage_type = session.scalar(
                select(Workspace.storage_type).where(Workspace.id == job.workspace_id)
            )
            if storage_type is None:
                logger.error(
                    "[MemoryReembed] workspace missing, aborting job snapshot: "
                    "job=%s workspace=%s",
                    job_id,
                    job.workspace_id,
                )
                raise ReembedWorkspaceMissingError(
                    f"workspace not found: job={job_id} workspace={job.workspace_id}"
                )
            return ReembedJobSnapshot(
                id=str(job.id),
                workspace_id=job.workspace_id,
                tenant_id=job.tenant_id,
                status=job.status,
                new_embedding_config_id=str(job.new_embedding_config_id),
                old_model_name=job.old_model_name,
                new_model_name=job.new_model_name,
                created_at=job.created_at,
                started_at=job.started_at,
                finished_at=job.finished_at,
                total_end_users=int(job.total_end_users or 0),
                total_nodes=int(job.total_nodes or 0),
                processed_nodes=int(job.processed_nodes or 0),
                failed_nodes=int(job.failed_nodes or 0),
                error=job.error,
                storage_type=storage_type,
            )

    def workspace_targets_model(
        self, workspace_id: UUID, target_config_id: str
    ) -> bool:
        with self._sessions.begin() as session:
            current = session.scalar(
                select(Workspace.embedding).where(Workspace.id == workspace_id)
            )
        return current is not None and str(current) == str(target_config_id)

    def newer_active_job_exists(
        self, workspace_id: UUID, created_at: datetime | None, job_id: str
    ) -> bool:
        job_uuid = _as_uuid(job_id)
        if job_uuid is None or created_at is None:
            return False
        with self._sessions.begin() as session:
            count = session.scalar(
                select(func.count(MemoryReembedJob.id)).where(
                    MemoryReembedJob.workspace_id == workspace_id,
                    MemoryReembedJob.status.in_(ACTIVE_JOB_STATUSES),
                    MemoryReembedJob.id != job_uuid,
                    MemoryReembedJob.created_at > created_at,
                )
            )
        return bool(count)

    def list_active_jobs(self, limit: int = 200) -> list[ActiveReembedJob]:
        with self._sessions.begin() as session:
            rows = session.execute(
                select(
                    MemoryReembedJob.id,
                    MemoryReembedJob.status,
                    MemoryReembedJob.created_at,
                    MemoryReembedJob.started_at,
                )
                .where(MemoryReembedJob.status.in_(ACTIVE_JOB_STATUSES))
                .order_by(MemoryReembedJob.created_at.asc())
                .limit(limit)
            ).all()
        return [
            ActiveReembedJob(
                id=str(row[0]),
                status=row[1],
                created_at=row[2],
                started_at=row[3],
            )
            for row in rows
        ]

    def workspace_missing_for_job(self, job_id: str) -> bool:
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return False
        with self._sessions.begin() as session:
            workspace_id = session.scalar(
                select(MemoryReembedJob.workspace_id).where(
                    MemoryReembedJob.id == job_uuid
                )
            )
            if workspace_id is None:
                job_exists = (
                    session.scalar(
                        select(MemoryReembedJob.id).where(
                            MemoryReembedJob.id == job_uuid
                        )
                    )
                    is not None
                )
                return job_exists
            return (
                session.scalar(select(Workspace.id).where(Workspace.id == workspace_id))
                is None
            )

    def get_job_user(
        self, job_id: str, end_user_id: str
    ) -> ReembedJobUserRow | None:
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return None
        with self._sessions.begin() as session:
            row = (
                session.execute(
                    select(MemoryReembedJobUser).where(
                        MemoryReembedJobUser.job_id == job_uuid,
                        MemoryReembedJobUser.end_user_id == end_user_id,
                    )
                )
                .scalars()
                .first()
            )
            if row is None:
                return None
            return ReembedJobUserRow(
                end_user_id=row.end_user_id,
                status=row.status,
                attempts=int(row.attempts or 0),
                processed_nodes=int(row.processed_nodes or 0),
                failed_nodes=int(row.failed_nodes or 0),
                last_error=row.last_error,
            )

    def claimable_end_users_page(
        self,
        job_id: str,
        *,
        max_attempts: int,
        stale_before: datetime,
        after_end_user_id: str | None,
        limit: int,
    ) -> list[str]:
        """Keyset page over claimable job users ordered by end_user_id."""
        job_uuid = _as_uuid(job_id)
        if job_uuid is None or limit <= 0:
            return []
        users = MemoryReembedJobUser
        stmt = select(users.end_user_id).where(
            users.job_id == job_uuid,
            or_(
                users.status == ReembedUserStatus.pending.value,
                and_(
                    users.status == ReembedUserStatus.failed.value,
                    users.attempts < max_attempts,
                ),
                and_(
                    users.status == ReembedUserStatus.running.value,
                    users.attempts < max_attempts,
                    users.updated_at < stale_before,
                ),
            ),
        )
        if after_end_user_id is not None:
            stmt = stmt.where(users.end_user_id > after_end_user_id)
        with self._sessions.begin() as session:
            rows = session.execute(
                stmt.order_by(users.end_user_id.asc()).limit(limit)
            ).all()
        return [str(row[0]) for row in rows]

    def fail_stale_job_users(
        self, job_id: str, *, stale_before: datetime
    ) -> int:
        """Demote stale ``running`` rows to ``failed`` so a retry can claim them.

        A worker killed without a chance to write back (SIGKILL, hard timeout,
        killed container) leaves its row in ``running``.
        ``claimable_end_users_page`` still selects it, but ``start_job_user``
        only admits ``pending`` / ``failed``, so the re-dispatched unit would be
        skipped forever and ``finalize_job_if_complete`` would keep the job
        running. Recording the row as ``failed`` is what the dead worker would
        have done; ``attempts`` stays as spent by ``start_job_user`` and
        ``last_error`` is left alone (NULL still marks the worker-crashed
        shape).
        """
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return 0
        with self._sessions.begin() as session:
            updated = session.execute(
                update(MemoryReembedJobUser)
                .where(
                    MemoryReembedJobUser.job_id == job_uuid,
                    MemoryReembedJobUser.status == ReembedUserStatus.running.value,
                    MemoryReembedJobUser.updated_at < stale_before,
                )
                .values(
                    status=ReembedUserStatus.failed.value,
                    updated_at=utc_now_naive(),
                )
                .execution_options(synchronize_session=False)
            )
        return int(updated.rowcount or 0)

    # ----------------------------------------------------------------- writes

    def start_job_running(self, job_id: str) -> bool:
        """Mark an active job running without overwriting its first start.

        Returns ``False`` when the job is missing or no longer active, in
        which case the fan-out must not read users or dispatch units.
        """
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return False
        with self._sessions.begin() as session:
            updated = session.execute(
                update(MemoryReembedJob)
                .where(
                    MemoryReembedJob.id == job_uuid,
                    MemoryReembedJob.status.in_(ACTIVE_JOB_STATUSES),
                )
                .values(
                    status=ReembedJobStatus.running.value,
                    # A repeated dispatch must not overwrite the first start.
                    started_at=func.coalesce(
                        MemoryReembedJob.started_at, utc_now_naive()
                    ),
                )
                .execution_options(synchronize_session=False)
            )
        return bool(updated.rowcount)

    def active_end_user_page(
        self,
        workspace_id: UUID,
        *,
        after_end_user_id: str | None,
        limit: int,
    ) -> list[str]:
        """Keyset page over active end_users ordered by primary key id."""
        if limit <= 0:
            return []
        stmt = select(EndUser.id).where(
            EndUser.workspace_id == workspace_id,
            EndUser.is_active.is_(True),
        )
        if after_end_user_id is not None:
            cursor = _as_uuid(after_end_user_id)
            if cursor is None:
                raise ValueError(
                    f"invalid end_user pagination cursor: {after_end_user_id!r}"
                )
            stmt = stmt.where(EndUser.id > cursor)
        with self._sessions.begin() as session:
            rows = session.execute(
                stmt.order_by(EndUser.id.asc()).limit(limit)
            ).all()
        return [str(row[0]) for row in rows]

    def mark_job_failed(
        self, job_id: str, *, error: str
    ) -> MarkFailedContext | None:
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return None
        with self._sessions.begin() as session:
            job = (
                session.execute(
                    select(MemoryReembedJob).where(MemoryReembedJob.id == job_uuid)
                )
                .scalars()
                .first()
            )
            if job is None:
                return None
            context = MarkFailedContext(
                tenant_id=str(job.tenant_id),
                workspace_id=str(job.workspace_id),
                old_model_name=job.old_model_name,
                new_model_name=job.new_model_name,
                total_end_users=int(job.total_end_users or 0),
                total_nodes=int(job.total_nodes or 0),
            )
            updated = session.execute(
                update(MemoryReembedJob)
                .where(
                    MemoryReembedJob.id == job_uuid,
                    MemoryReembedJob.status.in_(ACTIVE_JOB_STATUSES),
                    ~exists(
                        select(MemoryReembedJobUser.id).where(
                            MemoryReembedJobUser.job_id == job_uuid
                        )
                    ),
                )
                .values(
                    status=ReembedJobStatus.failed.value,
                    finished_at=utc_now_naive(),
                    error=error,
                )
                .execution_options(synchronize_session=False)
            )
        if not updated.rowcount:
            return None
        return context

    def ensure_job_users(self, job_id: str, node_counts: dict[str, int]) -> int:
        """Insert one fan-out page of job_user rows, idempotently.

        The page is split again so a single INSERT stays well below
        PostgreSQL's 65535 bind parameter limit. The caller refreshes the job
        counters once after all pages have been processed.
        """
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return 0
        now = utc_now_naive()
        inserted = 0
        with self._sessions.begin() as session:
            entries = iter(node_counts.items())
            while batch := list(islice(entries, _ENSURE_JOB_USERS_BATCH_SIZE)):
                result = session.execute(
                    pg_insert(MemoryReembedJobUser)
                    .values(
                        [
                            {
                                "id": uuid.uuid4(),
                                "job_id": job_uuid,
                                "end_user_id": end_user_id,
                                "status": ReembedUserStatus.pending.value,
                                "total_nodes": total_nodes,
                                "created_at": now,
                                "updated_at": now,
                            }
                            for end_user_id, total_nodes in batch
                        ]
                    )
                    .on_conflict_do_nothing(
                        index_elements=["job_id", "end_user_id"],
                    )
                )
                inserted += max(int(result.rowcount or 0), 0)
        return inserted

    def start_job_user(self, job_id: str, end_user_id: str) -> int:
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return 0
        with self._sessions.begin() as session:
            updated = session.execute(
                update(MemoryReembedJobUser)
                .where(
                    MemoryReembedJobUser.job_id == job_uuid,
                    MemoryReembedJobUser.end_user_id == end_user_id,
                    MemoryReembedJobUser.status.in_(
                        [
                            ReembedUserStatus.pending.value,
                            ReembedUserStatus.failed.value,
                        ]
                    ),
                )
                .values(
                    status=ReembedUserStatus.running.value,
                    attempts=MemoryReembedJobUser.attempts + 1,
                    updated_at=utc_now_naive(),
                )
                .execution_options(synchronize_session=False)
            )
            if not updated.rowcount:
                return 0
            attempts = session.scalar(
                select(MemoryReembedJobUser.attempts).where(
                    MemoryReembedJobUser.job_id == job_uuid,
                    MemoryReembedJobUser.end_user_id == end_user_id,
                )
            )
        return int(attempts or 0)

    def touch_job_user(
        self, job_id: str, end_user_id: str, *, attempts: int
    ) -> bool:
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return False
        with self._sessions.begin() as session:
            updated = session.execute(
                update(MemoryReembedJobUser)
                .where(
                    MemoryReembedJobUser.job_id == job_uuid,
                    MemoryReembedJobUser.end_user_id == end_user_id,
                    MemoryReembedJobUser.status == ReembedUserStatus.running.value,
                    MemoryReembedJobUser.attempts == attempts,
                )
                .values(updated_at=utc_now_naive())
                .execution_options(synchronize_session=False)
            )
        return bool(updated.rowcount)

    def finish_job_user(
        self,
        job_id: str,
        end_user_id: str,
        *,
        attempts: int,
        processed_nodes: int,
        failed_nodes: int,
        error: str | None = None,
    ) -> str | None:
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return ReembedUserStatus.pending.value
        status = (
            ReembedUserStatus.failed.value
            if error is not None
            else ReembedUserStatus.done.value
        )
        with self._sessions.begin() as session:
            updated = session.execute(
                update(MemoryReembedJobUser)
                .where(
                    MemoryReembedJobUser.job_id == job_uuid,
                    MemoryReembedJobUser.end_user_id == end_user_id,
                    MemoryReembedJobUser.status == ReembedUserStatus.running.value,
                    MemoryReembedJobUser.attempts == attempts,
                )
                .values(
                    status=status,
                    processed_nodes=processed_nodes,
                    failed_nodes=failed_nodes,
                    last_error=error,
                    updated_at=utc_now_naive(),
                )
                .execution_options(synchronize_session=False)
            )
        if not updated.rowcount:
            logger.warning(
                "[MemoryReembed] finish_job_user skipped: row no longer owned "
                "(claim expired or taken over) job=%s end_user=%s expected_attempts=%s",
                job_id,
                end_user_id,
                attempts,
            )
            return None
        self.refresh_job_counters(job_id)
        return status

    def fail_job_user(
        self,
        job_id: str,
        end_user_id: str,
        *,
        attempts: int,
        error: str,
    ) -> bool:
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return False
        with self._sessions.begin() as session:
            updated = session.execute(
                update(MemoryReembedJobUser)
                .where(
                    MemoryReembedJobUser.job_id == job_uuid,
                    MemoryReembedJobUser.end_user_id == end_user_id,
                    MemoryReembedJobUser.status == ReembedUserStatus.running.value,
                    MemoryReembedJobUser.attempts == attempts,
                )
                .values(
                    status=ReembedUserStatus.failed.value,
                    last_error=error,
                    updated_at=utc_now_naive(),
                )
                .execution_options(synchronize_session=False)
            )
        if updated.rowcount:
            self.refresh_job_counters(job_id)
        return bool(updated.rowcount)

    def release_job_user(
        self, job_id: str, end_user_id: str, *, attempts: int
    ) -> bool:
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return False
        with self._sessions.begin() as session:
            updated = session.execute(
                update(MemoryReembedJobUser)
                .where(
                    MemoryReembedJobUser.job_id == job_uuid,
                    MemoryReembedJobUser.end_user_id == end_user_id,
                    MemoryReembedJobUser.status == ReembedUserStatus.running.value,
                    MemoryReembedJobUser.attempts == attempts,
                )
                .values(
                    status=ReembedUserStatus.pending.value,
                    updated_at=utc_now_naive(),
                )
                .execution_options(synchronize_session=False)
            )
        return bool(updated.rowcount)

    # --------------------------------------------------------------- counters

    def refresh_job_counters(self, job_id: str) -> dict[str, int]:
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return {}
        users = MemoryReembedJobUser
        rebuilt_nodes = case(
            (users.status == ReembedUserStatus.done.value, users.total_nodes),
            else_=users.processed_nodes,
        )
        with self._sessions.begin() as session:
            row = session.execute(
                select(
                    func.count(users.id),
                    func.count(users.id).filter(
                        users.status == ReembedUserStatus.done.value
                    ),
                    func.coalesce(func.sum(users.total_nodes), 0),
                    func.coalesce(func.sum(rebuilt_nodes), 0),
                    func.coalesce(func.sum(users.failed_nodes), 0),
                ).where(users.job_id == job_uuid)
            ).one()
            counters = {
                "total_end_users": int(row[0] or 0),
                "processed_end_users": int(row[1] or 0),
                "processed_nodes": int(row[3] or 0),
                "failed_nodes": int(row[4] or 0),
                "total_nodes": int(row[2] or 0),
            }
            session.execute(
                update(MemoryReembedJob)
                .where(
                    MemoryReembedJob.id == job_uuid,
                    MemoryReembedJob.status.in_(ACTIVE_JOB_STATUSES),
                )
                .values(counters)
                .execution_options(synchronize_session=False)
            )
        return counters

    def finalize_job_if_complete(
        self,
        job_id: str,
        *,
        allow_empty: bool = False,
        max_attempts: int,
        stale_before: datetime,
    ) -> ReembedFinalizeOutcome | None:
        job_uuid = _as_uuid(job_id)
        if job_uuid is None:
            return None
        users = MemoryReembedJobUser

        def exhausted():
            return and_(
                users.attempts >= max_attempts,
                or_(
                    users.status == ReembedUserStatus.failed.value,
                    and_(
                        users.status == ReembedUserStatus.running.value,
                        users.updated_at < stale_before,
                    ),
                ),
            )

        with self._sessions.begin() as session:
            job = (
                session.execute(
                    select(MemoryReembedJob).where(MemoryReembedJob.id == job_uuid)
                )
                .scalars()
                .first()
            )
            if job is None or job.status not in ACTIVE_JOB_STATUSES:
                return None
            if not allow_empty:
                total_rows = session.scalar(
                    select(func.count(users.id)).where(users.job_id == job_uuid)
                )
                if int(total_rows or 0) == 0:
                    return None
            outstanding = session.scalar(
                select(func.count(users.id)).where(
                    users.job_id == job_uuid,
                    users.status != ReembedUserStatus.done.value,
                    ~exhausted(),
                )
            )
            if int(outstanding or 0) > 0:
                return None
            failed_users = session.scalar(
                select(func.count(users.id)).where(
                    users.job_id == job_uuid,
                    exhausted(),
                )
            )
            failure = session.scalar(
                select(users.last_error)
                .where(
                    users.job_id == job_uuid,
                    users.last_error.isnot(None),
                )
                .order_by(users.updated_at.desc())
                .limit(1)
            )
            failed_count = int(failed_users or 0)
            worker_crashed = bool(failed_count) and failure is None
            if worker_crashed:
                failure = "worker stopped before recording an error"
            status = (
                ReembedJobStatus.failed.value
                if failed_count
                else ReembedJobStatus.succeeded.value
            )
            existing_error = job.error
            final_error = existing_error or (
                f"failed_end_users={failed_count}: {failure}"
                if status == ReembedJobStatus.failed.value
                else None
            )
            outcome = ReembedFinalizeOutcome(
                status=status,
                job_id=job_id,
                tenant_id=str(job.tenant_id),
                workspace_id=str(job.workspace_id),
                old_model_name=job.old_model_name,
                new_model_name=job.new_model_name,
                total_end_users=int(job.total_end_users or 0),
                total_nodes=int(job.total_nodes or 0),
                processed_nodes=int(job.processed_nodes or 0),
                failed_end_users=failed_count,
                failed_nodes=int(job.failed_nodes or 0),
                error=final_error,
                worker_crashed=worker_crashed,
            )
            updated = session.execute(
                update(MemoryReembedJob)
                .where(
                    MemoryReembedJob.id == job_uuid,
                    MemoryReembedJob.status.in_(ACTIVE_JOB_STATUSES),
                )
                .values(
                    status=status,
                    finished_at=utc_now_naive(),
                    error=final_error,
                )
                .execution_options(synchronize_session=False)
            )
        if not updated.rowcount:
            return None
        return outcome


__all__ = ["PostgresReembedJobStore"]
