"""Re-embed orchestrator: fan-out driver, per-user rebuild and reconciler.

Ported from the API's ``memory_reembed_orchestrator`` and the task-facing half
of ``memory_reembed_service``. The read-only status/retry endpoints already
live in ``memory-profile``; this module owns the Celery-facing state machine
only.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import UTC, datetime, timedelta

from memory_storage_schema import EMBEDDING_DIMENSIONS, is_supported_embedding_dimension

from src.application.ports.reembed import (
    REEMBED_FANOUT_PAGE_SIZE,
    JobSupersededError,
    ReembedAlertReporter,
    ReembedDegradeCache,
    ReembedJobSnapshot,
    ReembedJobStore,
    ReembedNodeStore,
    ReembedRagStore,
    ReembedStateStore,
    ReembedTaskResult,
    ReembedWorkspaceMissingError,
)
from src.application.ports.shared.embedding_model_factory import EmbeddingModelFactory
from src.application.ports.shared.publishing import UnitPublisher
from src.application.reembed.engine import (
    rebuild_end_user_vectors,
    rebuild_rag_end_user_vectors,
)
from src.domain.reembed.policies import (
    EMBEDDING_PROBE_FAILED,
    END_USER_REBUILD_FAILED,
    REEMBED_MAX_ATTEMPTS,
    REEMBED_PENDING_REDISPATCH_SECONDS,
    REEMBED_STALE_RUNNING_SECONDS,
    TERMINAL_JOB_STATUSES,
    UNSUPPORTED_EMBEDDING_DIMENSION,
    WORKER_CRASHED,
    ReembedJobStatus,
    ReembedUserStatus,
    is_user_terminal,
)
from src.domain.shared.clock import utc_now_naive
from src.domain.shared.ids import ModelConfigId, TenantId

logger = logging.getLogger(__name__)


def _timestamp_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


def _as_uuid(value: object) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


class ReembedService:
    def __init__(
        self,
        *,
        job_store: ReembedJobStore,
        state: ReembedStateStore,
        degrade_cache: ReembedDegradeCache,
        embedder_factory: EmbeddingModelFactory,
        node_store: ReembedNodeStore,
        rag_store: ReembedRagStore,
        alerts: ReembedAlertReporter,
        publisher: UnitPublisher,
        embedding_batch_size: int,
    ) -> None:
        self._jobs = job_store
        self._state = state
        self._degrade_cache = degrade_cache
        self._embedder_factory = embedder_factory
        self._nodes = node_store
        self._rag = rag_store
        self._alerts = alerts
        self._publisher = publisher
        self._embedding_batch_size = embedding_batch_size

    # ------------------------------------------------------------ alert helpers

    def _report_failure(
        self,
        *,
        job_id: str,
        tenant_id: str,
        workspace_id: str,
        reason_code: str,
        old_model_name: str | None,
        new_model_name: str | None,
        total_end_users: int,
        failed_end_users: int,
        total_nodes: int,
        processed_nodes: int,
        failed_nodes: int,
        error: str | None,
    ) -> None:
        if not workspace_id:
            return
        try:
            self._alerts.report_failure(
                job_id=job_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                reason_code=reason_code,
                old_model_name=old_model_name,
                new_model_name=new_model_name,
                total_end_users=total_end_users,
                failed_end_users=failed_end_users,
                total_nodes=total_nodes,
                processed_nodes=processed_nodes,
                failed_nodes=failed_nodes,
                error=error,
                failed_at_ms=_timestamp_ms(),
            )
        except Exception:  # noqa: BLE001 - notifications never alter state
            logger.exception(
                "[MemoryReembedAlert] alert report failed without changing job state "
                "job=%s reason_code=%s",
                job_id,
                reason_code,
            )

    def _report_completion(
        self,
        *,
        job_id: str,
        tenant_id: str,
        workspace_id: str,
        old_model_name: str | None,
        new_model_name: str | None,
        total_end_users: int,
        total_nodes: int,
        processed_nodes: int,
    ) -> None:
        if not job_id or not workspace_id:
            logger.error(
                "[MemoryReembedAlert] completion without identity; alert skipped "
                "job=%s workspace=%s",
                job_id,
                workspace_id,
            )
            return
        try:
            self._alerts.report_completion(
                job_id=job_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                old_model_name=old_model_name,
                new_model_name=new_model_name,
                total_end_users=total_end_users,
                total_nodes=total_nodes,
                processed_nodes=processed_nodes,
                completed_at_ms=_timestamp_ms(),
            )
        except Exception:  # noqa: BLE001 - notifications never alter state
            logger.exception(
                "[MemoryReembedAlert] completion report failed without changing job "
                "state job=%s",
                job_id,
            )

    # ------------------------------------------------------- state transitions

    def _mark_job_failed(
        self,
        job_id: str,
        *,
        error: str,
        reason_code: str | None = None,
        notify: bool = True,
    ) -> bool:
        context = self._jobs.mark_job_failed(job_id, error=error)
        if context is None:
            return False
        if not notify:
            logger.info(
                "[MemoryReembed] job stopped without notifying: job=%s error=%s",
                job_id,
                error,
            )
            return True
        if not reason_code:
            raise ValueError("reason_code is required when notify=True")
        self._report_failure(
            job_id=job_id,
            tenant_id=context.tenant_id,
            workspace_id=context.workspace_id,
            reason_code=reason_code,
            old_model_name=context.old_model_name,
            new_model_name=context.new_model_name,
            total_end_users=context.total_end_users,
            failed_end_users=0,
            total_nodes=context.total_nodes,
            processed_nodes=0,
            failed_nodes=0,
            error=error,
        )
        return True

    def _finalize_job_if_complete(
        self, job_id: str, *, allow_empty: bool = False
    ) -> str | None:
        stale_before = utc_now_naive() - timedelta(
            seconds=REEMBED_STALE_RUNNING_SECONDS
        )
        outcome = self._jobs.finalize_job_if_complete(
            job_id,
            allow_empty=allow_empty,
            max_attempts=REEMBED_MAX_ATTEMPTS,
            stale_before=stale_before,
        )
        if outcome is None:
            return None
        if outcome.status == ReembedJobStatus.failed.value:
            self._report_failure(
                job_id=job_id,
                tenant_id=outcome.tenant_id,
                workspace_id=outcome.workspace_id,
                reason_code=(
                    WORKER_CRASHED
                    if outcome.worker_crashed
                    else END_USER_REBUILD_FAILED
                ),
                old_model_name=outcome.old_model_name,
                new_model_name=outcome.new_model_name,
                total_end_users=outcome.total_end_users,
                failed_end_users=outcome.failed_end_users,
                total_nodes=outcome.total_nodes,
                processed_nodes=outcome.processed_nodes,
                failed_nodes=outcome.failed_nodes,
                error=outcome.error,
            )
        else:
            self._report_completion(
                job_id=job_id,
                tenant_id=outcome.tenant_id,
                workspace_id=outcome.workspace_id,
                old_model_name=outcome.old_model_name,
                new_model_name=outcome.new_model_name,
                total_end_users=outcome.total_end_users,
                total_nodes=outcome.total_nodes,
                processed_nodes=outcome.processed_nodes,
            )
        logger.info(
            "[MemoryReembed] job finalized: job=%s status=%s failed_end_users=%s",
            job_id,
            outcome.status,
            outcome.failed_end_users,
        )
        return outcome.status

    def _is_current_job(self, snapshot: ReembedJobSnapshot) -> bool:
        if not self._jobs.workspace_targets_model(
            snapshot.workspace_id, snapshot.new_embedding_config_id
        ):
            return False
        return not self._jobs.newer_active_job_exists(
            snapshot.workspace_id,
            snapshot.created_at,
            snapshot.id,
        )

    # -------------------------------------------------------------- embedding

    def _embedder_for(self, snapshot: ReembedJobSnapshot):
        return self._embedder_factory.embedding_model(
            ModelConfigId(_as_uuid(snapshot.new_embedding_config_id)),
            TenantId(snapshot.tenant_id),
        )

    def _probe_dimension(self, snapshot: ReembedJobSnapshot):
        embedder = self._embedder_for(snapshot)
        try:
            vectors = embedder.embed_documents(["dimension probe"])
        except Exception as exc:  # noqa: BLE001 - reported as probe failure
            return None, f"embedding probe failed: {exc}", EMBEDDING_PROBE_FAILED
        if not vectors or not vectors[0]:
            # Empty provider output is a transient probe failure, not an
            # unsupported dimension (which would permanently fail the job).
            return (
                None,
                "embedding probe returned no vector",
                EMBEDDING_PROBE_FAILED,
            )
        dimension = len(vectors[0])
        if not is_supported_embedding_dimension(dimension):
            return (
                None,
                f"unsupported embedding dimension {dimension}; "
                f"expected one of {EMBEDDING_DIMENSIONS}",
                UNSUPPORTED_EMBEDDING_DIMENSION,
            )
        return embedder, None, None

    # ------------------------------------------------------------------ driver

    def run_job(self, job_id: str, owner: str) -> ReembedTaskResult:
        """Fan out one job: self-check, probe, inventory and dispatch units."""

        start_time = time.time()
        try:
            snapshot = self._jobs.snapshot(job_id)
        except ReembedWorkspaceMissingError:
            if self._mark_job_failed(
                job_id,
                error="workspace not found; job cannot proceed",
                notify=False,
            ):
                logger.error(
                    "[MemoryReembed] job failed: workspace missing: job=%s",
                    job_id,
                )
            else:
                logger.error(
                    "[MemoryReembed] workspace missing but job owns rows; "
                    "needs manual cleanup: job=%s",
                    job_id,
                )
            return ReembedTaskResult(
                {"status": "WORKSPACE_MISSING", "job_id": job_id,
                 "elapsed_time": time.time() - start_time}
            )
        if snapshot is None:
            logger.warning("[MemoryReembed] job not found: job=%s", job_id)
            return ReembedTaskResult(
                {"status": "MISSING", "job_id": job_id,
                 "elapsed_time": time.time() - start_time}
            )
        if snapshot.status in TERMINAL_JOB_STATUSES:
            return ReembedTaskResult(
                {"status": "ALREADY_TERMINAL",
                 "job_status": snapshot.status,
                 "job_id": job_id,
                 "elapsed_time": time.time() - start_time}
            )

        if not self._is_current_job(snapshot):
            if self._mark_job_failed(
                job_id,
                error=(
                    "本任务已不再对应当前工作空间的嵌入模型（或已有更新的在途任务），"
                    "因此未执行重建"
                ),
                notify=False,
            ):
                logger.info(
                    "[MemoryReembed] job stopped itself at fan-out (no longer "
                    "current): job=%s",
                    job_id,
                )
                result = {
                    "status": "OBSOLETE",
                    "job_id": job_id,
                    "elapsed_time": time.time() - start_time,
                }
                return ReembedTaskResult(result)
            logger.warning(
                "[MemoryReembed] job is no longer current but owns rows; not "
                "judging it here: job=%s",
                job_id,
            )
            return ReembedTaskResult(
                {"status": "DEFERRED", "job_id": job_id,
                 "elapsed_time": time.time() - start_time}
            )

        holder = self._state.claim_job(job_id, owner)
        if holder != owner:
            if not holder:
                # Ownership could not be confirmed after a Redis race; leave
                # the job to the next reconciler sweep instead of pretending
                # another worker holds it or fanning out unsupervised.
                return ReembedTaskResult(
                    {"status": "DEFERRED", "job_id": job_id,
                     "elapsed_time": time.time() - start_time}
                )
            return ReembedTaskResult(
                {"status": "ALREADY_RUNNING", "owner": holder, "job_id": job_id,
                 "elapsed_time": time.time() - start_time}
            )

        # Redis claims are best-effort: when Redis is unavailable (or a driver
        # is redelivered) more than one driver may fan out. Duplicate work is
        # harmless because per-user admission is enforced in PostgreSQL:
        # claim_end_user plus start_job_user's row CAS admit only one worker
        # per end_user, and ensure_job_users is ON CONFLICT DO NOTHING.

        try:
            _embedder, dimension_error, failure_reason = self._probe_dimension(
                snapshot
            )
            if dimension_error is not None:
                if not self._mark_job_failed(
                    job_id,
                    error=dimension_error,
                    reason_code=failure_reason,
                ):
                    logger.warning(
                        "[MemoryReembed] probe failed on a job that already owns "
                        "rows; leaving it to the reconciler: job=%s error=%s",
                        job_id,
                        dimension_error,
                    )
                    return ReembedTaskResult(
                        {"status": "DEFERRED", "error": dimension_error,
                         "job_id": job_id,
                         "elapsed_time": time.time() - start_time}
                    )
                logger.error(
                    "[MemoryReembed] embedding dimension rejected: job=%s error=%s",
                    job_id,
                    dimension_error,
                )
                return ReembedTaskResult(
                    {"status": "REJECTED", "error": dimension_error,
                     "job_id": job_id,
                     "elapsed_time": time.time() - start_time}
                )

            is_rag = (
                str(snapshot.storage_type or "").strip().lower() == "rag"
            )
            if not self._jobs.start_job_running(job_id):
                # The job became terminal (or vanished) between the snapshot
                # and the guarded transition; another worker owns its final
                # state. Do not aggregate counters, finalize, or clear the
                # job-scoped heartbeat here: it is not necessarily ours.
                logger.info(
                    "[MemoryReembed] fan-out skipped: job=%s no longer active",
                    job_id,
                )
                return ReembedTaskResult(
                    {"status": "SKIPPED", "reason": "job_not_active",
                     "job_id": job_id,
                     "elapsed_time": time.time() - start_time}
                )
            active_end_users = 0
            with_nodes = 0
            dispatched = 0
            total_rows = 0
            try:
                after_end_user_id: str | None = None
                while True:
                    # Renew before the page read as well: the first query has
                    # no prior touch from this fan-out, and a slow query must
                    # not let the reconciler treat the job as dead.
                    self._state.touch_job_heartbeat(job_id)
                    page = self._jobs.active_end_user_page(
                        snapshot.workspace_id,
                        after_end_user_id=after_end_user_id,
                        limit=REEMBED_FANOUT_PAGE_SIZE,
                    )
                    if not page:
                        break
                    active_end_users += len(page)
                    after_end_user_id = page[-1]
                    # Keep the heartbeat fresh while a large workspace is
                    # scanned page by page; the touch happens before the
                    # potentially slow inventory call.
                    self._state.touch_job_heartbeat(job_id)

                    if is_rag:
                        counts = self._rag.inventory_end_users(page)
                    else:
                        counts = self._nodes.inventory_end_users(page)
                    page_counts = {
                        user_id: total
                        for user_id, total in counts.items()
                        if total > 0
                    }
                    # Release the full page inventory before the insert
                    # allocates its per-row parameter dictionaries.
                    del counts
                    if page_counts:
                        self._jobs.ensure_job_users(job_id, page_counts)
                        # Count users encountered with nodes, not newly
                        # inserted rows: on a re-dispatch every row already
                        # exists (insert returns 0) yet still needs dispatch.
                        with_nodes += len(page_counts)
                    if len(page) < REEMBED_FANOUT_PAGE_SIZE:
                        # A short page is the tail of the workspace scan.
                        break

                self._state.touch_job_heartbeat(job_id)
                # Aggregated once over the whole fan-out instead of once per
                # page: the count query scans all job-user rows of the job.
                counters = self._jobs.refresh_job_counters(job_id)
                total_rows = int((counters or {}).get("total_end_users") or 0)

                if not with_nodes and total_rows == 0:
                    self._state.clear_job_heartbeat(job_id)
                    status = self._finalize_job_if_complete(
                        job_id, allow_empty=True
                    )
                    logger.info(
                        "[MemoryReembed] nothing to rebuild: job=%s end_users=%s "
                        "job_status=%s",
                        job_id,
                        active_end_users,
                        status,
                    )
                    return ReembedTaskResult(
                        {"status": "NOTHING_TO_DO", "total_end_users": 0,
                         "dispatched": 0, "job_id": job_id,
                         "elapsed_time": time.time() - start_time}
                    )

                # If with_nodes == 0 but rows already exist, an earlier
                # partial fan-out or failed publish pass left claimable rows.
                # The rows are authoritative, so fall through and dispatch
                # them instead of returning NOTHING_TO_DO.
                stale_before = utc_now_naive() - timedelta(
                    seconds=REEMBED_STALE_RUNNING_SECONDS
                )
                # A stale running row's worker died without writing its
                # outcome. claimable_end_users_page selects it, but
                # start_job_user only admits pending/failed, so demote it
                # first or every re-dispatch would be skipped forever.
                demoted = self._jobs.fail_stale_job_users(
                    job_id, stale_before=stale_before
                )
                if demoted:
                    logger.warning(
                        "[MemoryReembed] demoted stale running rows for retry: "
                        "job=%s rows=%s",
                        job_id,
                        demoted,
                    )
                failed_dispatches = 0
                after_dispatched_id: str | None = None
                while True:
                    # Renew per dispatch page: publishing up to 5000 units can
                    # outlast the heartbeat TTL.
                    self._state.touch_job_heartbeat(job_id)
                    pending = self._jobs.claimable_end_users_page(
                        job_id,
                        max_attempts=REEMBED_MAX_ATTEMPTS,
                        stale_before=stale_before,
                        after_end_user_id=after_dispatched_id,
                        limit=REEMBED_FANOUT_PAGE_SIZE,
                    )
                    if not pending:
                        break
                    after_dispatched_id = pending[-1]
                    # ``dispatched`` keeps its historical meaning: attempted
                    # publishes, including failures (a subset counted below).
                    # Failed rows stay claimable and are left to the next
                    # reconcile pass, not retried inside this cursor walk.
                    # Rows that fail later after being published here are
                    # likewise picked up by the reconciler, not this walk.
                    dispatched += len(pending)
                    for end_user_id in pending:
                        if (
                            self._publisher.publish_reembed_end_user(
                                job_id=job_id, end_user_id=end_user_id
                            )
                            is None
                        ):
                            failed_dispatches += 1
                    if len(pending) < REEMBED_FANOUT_PAGE_SIZE:
                        break
                if failed_dispatches:
                    logger.error(
                        "[MemoryReembed] fan-out dispatch failures: job=%s "
                        "failed=%s attempted=%s",
                        job_id,
                        failed_dispatches,
                        dispatched,
                    )
                    # The failed rows stay pending; drop the fan-out heartbeat
                    # so the reconciler re-scans this job on its next pass. A
                    # unit that did start renews the heartbeat on its first page.
                    self._state.clear_job_heartbeat(job_id)
            except Exception:
                logger.exception(
                    "[MemoryReembed] fan-out failed: job=%s", job_id
                )
                self._state.clear_job_heartbeat(job_id)
                raise
            logger.info(
                "[MemoryReembed] fan-out done: job=%s active_end_users=%s "
                "with_nodes=%s dispatches=%s",
                job_id,
                active_end_users,
                with_nodes,
                dispatched,
            )
            reported_total_end_users = with_nodes if with_nodes else total_rows
            return ReembedTaskResult(
                {
                    "status": "DISPATCHED",
                    "total_end_users": reported_total_end_users,
                    "dispatched": dispatched,
                    "job_id": job_id,
                    "elapsed_time": time.time() - start_time,
                }
            )
        finally:
            self._state.release_job_claim(job_id, owner)

    # --------------------------------------------------------------- per user

    def _record_crashed_end_user(
        self,
        job_id: str,
        end_user_id: str,
        attempts: int,
        exc: BaseException,
    ) -> None:
        error = f"unhandled {type(exc).__name__}: {exc}"
        try:
            recorded = self._jobs.fail_job_user(
                job_id,
                end_user_id,
                attempts=attempts,
                error=error,
            )
            final = self._finalize_job_if_complete(job_id)
        except Exception:  # noqa: BLE001
            logger.error(
                "[MemoryReembed] could not record a crashed attempt: job=%s "
                "end_user=%s attempts=%s error=%s",
                job_id,
                end_user_id,
                attempts,
                error,
                exc_info=True,
            )
            return
        if recorded and final is None:
            self._state.clear_job_heartbeat(job_id)
        logger.error(
            "[MemoryReembed] end_user attempt crashed: job=%s end_user=%s "
            "attempts=%s recorded=%s job_status=%s error=%s",
            job_id,
            end_user_id,
            attempts,
            recorded,
            final,
            error,
            exc_info=True,
        )

    def process_end_user(
        self, job_id: str, end_user_id: str, owner: str
    ) -> ReembedTaskResult:
        """Rebuild all vectors of one end_user (graph or RAG branch)."""

        start_time = time.time()
        try:
            snapshot = self._jobs.snapshot(job_id)
        except ReembedWorkspaceMissingError:
            return ReembedTaskResult(
                {"status": "WORKSPACE_MISSING", "job_id": job_id,
                 "end_user_id": end_user_id,
                 "elapsed_time": time.time() - start_time}
            )
        if snapshot is None:
            return ReembedTaskResult(
                {"status": "MISSING", "job_id": job_id,
                 "end_user_id": end_user_id,
                 "elapsed_time": time.time() - start_time}
            )
        if snapshot.status in TERMINAL_JOB_STATUSES:
            return ReembedTaskResult(
                {"status": "ABORTED", "reason": f"job_{snapshot.status}",
                 "job_id": job_id, "end_user_id": end_user_id,
                 "elapsed_time": time.time() - start_time}
            )
        row = self._jobs.get_job_user(job_id, end_user_id)
        if row is None:
            return ReembedTaskResult(
                {"status": "SKIPPED", "reason": "no_job_user_row",
                 "job_id": job_id, "end_user_id": end_user_id,
                 "elapsed_time": time.time() - start_time}
            )
        if row.status == ReembedUserStatus.done.value:
            return ReembedTaskResult(
                {"status": "SKIPPED", "reason": "already_done",
                 "job_id": job_id, "end_user_id": end_user_id,
                 "elapsed_time": time.time() - start_time}
            )
        if is_user_terminal(row.status, row.attempts):
            return ReembedTaskResult(
                {"status": "SKIPPED", "reason": "user_terminal",
                 "job_id": job_id, "end_user_id": end_user_id,
                 "elapsed_time": time.time() - start_time}
            )
        if not self._state.claim_end_user(job_id, end_user_id, owner):
            return ReembedTaskResult(
                {"status": "SKIPPED", "reason": "already_inflight",
                 "job_id": job_id, "end_user_id": end_user_id,
                 "elapsed_time": time.time() - start_time}
            )
        attempts = self._jobs.start_job_user(job_id, end_user_id)
        if attempts == 0:
            self._state.release_end_user_claim(job_id, end_user_id, owner)
            return ReembedTaskResult(
                {"status": "SKIPPED", "reason": "row_not_claimable",
                 "job_id": job_id, "end_user_id": end_user_id,
                 "elapsed_time": time.time() - start_time}
            )
        try:
            embedder = self._embedder_for(snapshot)

            def should_continue() -> bool:
                if not self._state.refresh_end_user_claim(
                    job_id, end_user_id, owner
                ):
                    return False
                self._state.touch_job_heartbeat(job_id)
                if not self._jobs.touch_job_user(
                    job_id, end_user_id, attempts=attempts
                ):
                    logger.warning(
                        "[MemoryReembed] touch_job_user failed (row taken over): "
                        "job=%s end_user=%s attempts=%s",
                        job_id,
                        end_user_id,
                        attempts,
                    )
                    return False
                return self._jobs.workspace_targets_model(
                    snapshot.workspace_id,
                    snapshot.new_embedding_config_id,
                )

            try:
                if (
                    str(snapshot.storage_type or "").strip().lower() == "rag"
                ):
                    outcome = rebuild_rag_end_user_vectors(
                        rag_store=self._rag,
                        state=self._state,
                        embedder=embedder,
                        job_id=job_id,
                        end_user_id=end_user_id,
                        embedding_batch_size=self._embedding_batch_size,
                        should_continue=should_continue,
                    )
                else:
                    outcome = rebuild_end_user_vectors(
                        storage=self._nodes,
                        state=self._state,
                        embedder=embedder,
                        job_id=job_id,
                        end_user_id=end_user_id,
                        embedding_batch_size=self._embedding_batch_size,
                        should_continue=should_continue,
                    )
            except JobSupersededError:
                self._jobs.release_job_user(
                    job_id, end_user_id, attempts=attempts
                )
                logger.info(
                    "[MemoryReembed] lost ownership of the rebuild, stop writing: "
                    "job=%s end_user=%s attempts=%s",
                    job_id,
                    end_user_id,
                    attempts,
                )
                return ReembedTaskResult(
                    {"status": "ABORTED", "reason": "lost_ownership",
                     "job_id": job_id, "end_user_id": end_user_id,
                     "elapsed_time": time.time() - start_time}
                )

            status = self._jobs.finish_job_user(
                job_id,
                end_user_id,
                attempts=attempts,
                processed_nodes=outcome.processed_nodes,
                failed_nodes=outcome.failed_nodes,
                error=outcome.error,
            )
            if status is None:
                logger.warning(
                    "[MemoryReembed] finish_job_user skipped (row taken over): "
                    "job=%s end_user=%s expected_attempts=%s",
                    job_id,
                    end_user_id,
                    attempts,
                )
                return ReembedTaskResult(
                    {
                        "status": "SKIPPED",
                        "reason": "row_taken_over",
                        "job_id": job_id,
                        "end_user_id": end_user_id,
                        "elapsed_time": time.time() - start_time,
                    }
                )
            if status == ReembedUserStatus.done.value:
                self._degrade_cache.invalidate(end_user_id)
            final = self._finalize_job_if_complete(job_id)
            if status != ReembedUserStatus.done.value and final is None:
                # Nothing further will renew the heartbeat; hand the retry to
                # the next reconcile pass instead of the heartbeat TTL.
                self._state.clear_job_heartbeat(job_id)
            logger.info(
                "[MemoryReembed] end_user %s: job=%s end_user=%s "
                "processed=%s failed=%s incomplete=%s attempts=%s job_status=%s",
                status,
                job_id,
                end_user_id,
                outcome.processed_nodes,
                outcome.failed_nodes,
                outcome.incomplete,
                attempts,
                final,
            )
            return ReembedTaskResult(
                {
                    "status": (
                        "SUCCESS"
                        if status == ReembedUserStatus.done.value
                        else "INCOMPLETE"
                    ),
                    "user_status": status,
                    "processed_nodes": outcome.processed_nodes,
                    "failed_nodes": outcome.failed_nodes,
                    "attempts": attempts,
                    "job_status": final,
                    "job_id": job_id,
                    "end_user_id": end_user_id,
                    "elapsed_time": time.time() - start_time,
                }
            )
        except Exception as exc:  # noqa: BLE001 - record then propagate
            self._record_crashed_end_user(
                job_id, end_user_id, attempts, exc
            )
            raise
        finally:
            self._state.release_end_user_claim(job_id, end_user_id, owner)

    # -------------------------------------------------------------- reconciler

    def reconcile_active_jobs(self) -> ReembedTaskResult:
        start_time = time.time()
        rows = self._jobs.list_active_jobs(limit=200)
        now = utc_now_naive()
        finalized = 0
        redispatched = 0
        skipped = 0
        stale_before = now - timedelta(seconds=REEMBED_STALE_RUNNING_SECONDS)
        for row in rows:
            # Demote rows whose worker died without writing back before
            # finalizing/redispatching, so an exhausted stale row finalizes
            # and a retryable one becomes claimable again.
            demoted = self._jobs.fail_stale_job_users(
                row.id, stale_before=stale_before
            )
            if demoted:
                logger.warning(
                    "[MemoryReembed] reconciler demoted stale running rows: "
                    "job=%s rows=%s",
                    row.id,
                    demoted,
                )
            if self._finalize_job_if_complete(row.id) is not None:
                finalized += 1
                continue

            heartbeat = self._state.has_job_heartbeat(row.id)
            if heartbeat is None:
                # Redis unavailable: cannot distinguish running from dead.
                skipped += 1
                continue
            if heartbeat:
                continue

            reference = row.started_at or row.created_at
            age = (
                (now - reference).total_seconds() if reference else 0
            )
            if (
                row.status == ReembedJobStatus.pending.value
                and age < REEMBED_PENDING_REDISPATCH_SECONDS
            ):
                continue

            if self._jobs.workspace_missing_for_job(row.id):
                if self._mark_job_failed(
                    row.id,
                    error="workspace not found; job cannot proceed",
                    notify=False,
                ):
                    logger.error(
                        "[MemoryReembed] reconciler failed job: workspace missing: "
                        "job=%s",
                        row.id,
                    )
                else:
                    logger.error(
                        "[MemoryReembed] reconciler skipped redispatch: workspace "
                        "missing and job owns rows, needs manual cleanup: job=%s",
                        row.id,
                    )
                skipped += 1
                continue

            if self._publisher.publish_reembed_job(job_id=row.id) is not None:
                redispatched += 1
                logger.info(
                    "[MemoryReembed] redispatched job=%s status=%s age=%.0fs",
                    row.id,
                    row.status,
                    age,
                )

        return ReembedTaskResult(
            {
                "status": "SUCCESS",
                "active_jobs": len(rows),
                "finalized": finalized,
                "redispatched": redispatched,
                "skipped": skipped,
                "elapsed_time": time.time() - start_time,
            }
        )


__all__ = ["ReembedService"]
