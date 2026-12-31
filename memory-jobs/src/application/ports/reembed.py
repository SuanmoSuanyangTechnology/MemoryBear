"""Ports and DTOs of the re-embed (existing vector rebuild) task domain.

Mirrors the API's ``memory_reembed_orchestrator`` / ``memory_reembed_service``
state machine over synchronous adapters owned by this service:

* PostgreSQL holds the authoritative job/user rows;
* Redis holds coordination claims, heartbeats and per-label page cursors;
* Neo4j (authoritative) + storage-outbox producer rebuilds graph node vectors;
* Elasticsearch rebuilds the dedicated RAG-memory index vectors;
* the model-service invoke seam builds embeddings for the new model.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from memory_storage_schema import MemoryNodeType

#: API ``storage/provider/base.py::SCAN_PAGE_SIZE``.
SCAN_PAGE_SIZE = 500
#: API ``reembedding_engine/inventory.py::INVENTORY_CHUNK_SIZE``.
INVENTORY_CHUNK_SIZE = 5_000
#: Maximum number of end_users materialized per fan-out page. Bounds the
#: driver's resident memory to one inventory/insert/dispatch page regardless of
#: how many end_users the workspace has.
REEMBED_FANOUT_PAGE_SIZE = INVENTORY_CHUNK_SIZE


class ReembedWorkspaceMissingError(RuntimeError):
    """A job row exists while its workspace is missing."""


class JobSupersededError(RuntimeError):
    """The job or end_user lost ownership; remaining pages must not write."""


@dataclass(frozen=True, slots=True)
class ReembedTarget:
    """One node label whose vector property the rebuild overwrites."""

    label: MemoryNodeType
    #: Graph property name without a dimension suffix.
    vector_field: str
    #: Source text property name.
    text_field: str


#: Every label whose write path produces a vector (API parity).
REEMBED_TARGETS: tuple[ReembedTarget, ...] = (
    ReembedTarget(MemoryNodeType.STATEMENT, "statement_embedding", "statement"),
    ReembedTarget(MemoryNodeType.CHUNK, "chunk_embedding", "content"),
    ReembedTarget(MemoryNodeType.EXTRACTED_ENTITY, "name_embedding", "name"),
    ReembedTarget(MemoryNodeType.MEMORY_SUMMARY, "summary_embedding", "content"),
    ReembedTarget(MemoryNodeType.SCENE_SUMMARY, "summary_embedding", "content"),
    ReembedTarget(MemoryNodeType.SCENE_COMMUNITY, "summary_embedding", "summary"),
    ReembedTarget(MemoryNodeType.COMMUNITY, "summary_embedding", "summary"),
    ReembedTarget(MemoryNodeType.PERCEPTUAL, "summary_embedding", "summary"),
    ReembedTarget(MemoryNodeType.DIALOGUE, "dialog_embedding", "content"),
    ReembedTarget(MemoryNodeType.USER_SOURCE, "text_embedding", "original_text"),
)


@dataclass(frozen=True, slots=True)
class ReembedJobSnapshot:
    id: str
    workspace_id: UUID
    tenant_id: UUID
    status: str
    new_embedding_config_id: str
    old_model_name: str | None
    new_model_name: str | None
    created_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    total_end_users: int
    total_nodes: int
    processed_nodes: int
    failed_nodes: int
    error: str | None
    storage_type: str | None


@dataclass(frozen=True, slots=True)
class ActiveReembedJob:
    id: str
    status: str
    created_at: datetime | None
    started_at: datetime | None


@dataclass(frozen=True, slots=True)
class ReembedJobUserRow:
    end_user_id: str
    status: str
    attempts: int
    processed_nodes: int
    failed_nodes: int
    last_error: str | None


@dataclass(frozen=True, slots=True)
class MarkFailedContext:
    """Job metadata captured before the guarded failed transition."""

    tenant_id: str
    workspace_id: str
    old_model_name: str | None
    new_model_name: str | None
    total_end_users: int
    total_nodes: int


@dataclass(frozen=True, slots=True)
class ReembedFinalizeOutcome:
    """The terminal write of ``finalize_job_if_complete`` and alert inputs."""

    status: str
    job_id: str
    tenant_id: str
    workspace_id: str
    old_model_name: str | None
    new_model_name: str | None
    total_end_users: int
    total_nodes: int
    processed_nodes: int
    failed_end_users: int
    failed_nodes: int
    error: str | None
    worker_crashed: bool


@dataclass(frozen=True, slots=True)
class EndUserRebuildResult:
    processed_nodes: int = 0
    failed_nodes: int = 0
    incomplete: bool = False
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ReembedTaskResult:
    """Wire result of a re-embed task (same keys the API tasks returned)."""

    values: dict[str, Any] = field(default_factory=dict)


class ReembedJobStore(Protocol):
    """Authoritative PostgreSQL state of jobs and per-user rows."""

    def snapshot(self, job_id: str) -> ReembedJobSnapshot | None: ...

    def workspace_targets_model(
        self, workspace_id: UUID, target_config_id: str
    ) -> bool: ...

    def newer_active_job_exists(
        self, workspace_id: UUID, created_at: datetime | None, job_id: str
    ) -> bool: ...

    def start_job_running(self, job_id: str) -> bool:
        """Transition an active job to running; return whether it applied.

        ``False`` means the job is missing or no longer active and the caller
        must not scan users, refresh counters or finalize it. The transition is
        a separate transaction from the subsequent paged end_user scan: the
        old single-transaction "user snapshot + transition" coupling is
        intentionally dropped, so activation changes during the scan may be
        observed. The ``memory_reembed_job_users`` rows remain the authority
        for which users belong to the job.
        """
        ...

    def active_end_user_page(
        self,
        workspace_id: UUID,
        *,
        after_end_user_id: str | None,
        limit: int,
    ) -> list[str]:
        """Return one keyset page of active end_user ids ordered by ``id``.

        ``after_end_user_id=None`` starts at the first page. Each subsequent
        call passes the last id of the previous page and receives only ids
        strictly greater than it in the column's ordering. A page shorter than
        ``limit`` (or empty) ends the scan. ``limit <= 0`` returns an empty
        list; an invalid cursor raises ``ValueError``. Pages use separate short
        transactions, so rows may change between pages.
        """
        ...

    def mark_job_failed(
        self, job_id: str, *, error: str
    ) -> MarkFailedContext | None: ...

    def list_active_jobs(self, limit: int = 200) -> list[ActiveReembedJob]: ...

    def workspace_missing_for_job(self, job_id: str) -> bool: ...

    def ensure_job_users(self, job_id: str, node_counts: dict[str, int]) -> int:
        """Insert the job_user rows of one fan-out page, idempotently.

        Returns the number of rows actually inserted. Job counters are
        refreshed once by the caller after all pages have been processed. Rows
        skipped by the unique-conflict guard are not counted, so ``0`` means
        the whole page was already present (not that it needs no dispatch).
        """
        ...

    def claimable_end_users_page(
        self,
        job_id: str,
        *,
        max_attempts: int,
        stale_before: datetime,
        after_end_user_id: str | None,
        limit: int,
    ) -> list[str]:
        """Return one keyset page of claimable end_user ids.

        Rows are ordered by ``end_user_id`` (column collation), replacing the
        former ``created_at`` ordering; dispatch order is not semantic.
        ``after_end_user_id=None`` starts at the first page and later calls
        pass the previous page's last id. ``limit <= 0`` returns an empty
        list. Rows that stop matching the claimability predicate are skipped
        and left to the reconciler.
        """
        ...

    def fail_stale_job_users(
        self, job_id: str, *, stale_before: datetime
    ) -> int:
        """Demote ``running`` rows older than ``stale_before`` to ``failed``.

        A stale ``running`` row belongs to a worker that died without writing
        its outcome. ``claimable_end_users_page`` treats it as re-dispatchable,
        but ``start_job_user`` only admits ``pending``/``failed``; without
        this transition every re-dispatch would be skipped and the job could
        never finalize. Returns the number of rows demoted.
        """
        ...

    def get_job_user(
        self, job_id: str, end_user_id: str
    ) -> ReembedJobUserRow | None: ...

    def start_job_user(self, job_id: str, end_user_id: str) -> int: ...

    def touch_job_user(
        self, job_id: str, end_user_id: str, *, attempts: int
    ) -> bool: ...

    def finish_job_user(
        self,
        job_id: str,
        end_user_id: str,
        *,
        attempts: int,
        processed_nodes: int,
        failed_nodes: int,
        error: str | None = None,
    ) -> str | None: ...

    def fail_job_user(
        self,
        job_id: str,
        end_user_id: str,
        *,
        attempts: int,
        error: str,
    ) -> bool: ...

    def release_job_user(
        self, job_id: str, end_user_id: str, *, attempts: int
    ) -> bool: ...

    def refresh_job_counters(self, job_id: str) -> dict[str, int]: ...

    def finalize_job_if_complete(
        self,
        job_id: str,
        *,
        allow_empty: bool = False,
        max_attempts: int,
        stale_before: datetime,
    ) -> ReembedFinalizeOutcome | None: ...


class ReembedStateStore(Protocol):
    """Redis coordination (claims, heartbeats, page cursors)."""

    def claim_job(self, job_id: str, owner: str) -> str:
        """Claim the fan-out for ``owner``; return the holder to compare.

        Returns ``owner`` when this caller holds the claim, including the
        degraded Redis-unavailable path (duplicate fan-out is safe because
        unit admission is guarded by PostgreSQL CAS). Returns another worker's
        token when held, or an empty string when ownership cannot be confirmed
        (e.g. a race lost twice); callers must treat any value other than
        ``owner`` as "not ours" and defer to the reconciler.
        """
        ...

    def release_job_claim(self, job_id: str, owner: str) -> bool: ...

    def touch_job_heartbeat(self, job_id: str) -> None: ...

    def clear_job_heartbeat(self, job_id: str) -> None: ...

    def has_job_heartbeat(self, job_id: str) -> bool | None: ...

    def claim_end_user(
        self, job_id: str, end_user_id: str, owner: str
    ) -> bool: ...

    def refresh_end_user_claim(
        self, job_id: str, end_user_id: str, owner: str
    ) -> bool: ...

    def release_end_user_claim(
        self, job_id: str, end_user_id: str, owner: str
    ) -> bool: ...

    def set_label_cursor(
        self, job_id: str, end_user_id: str, label: str, cursor: str
    ) -> None: ...

    def get_label_cursor(
        self, job_id: str, end_user_id: str, label: str
    ) -> str | None: ...

    def clear_label_cursors(self, job_id: str, end_user_id: str) -> None: ...


class ReembedDegradeCache(Protocol):
    """Drop the read path's ``should_degrade_semantic`` cache for one user."""

    def invalidate(self, end_user_id: str) -> None: ...


class ReembedNodeStore(Protocol):
    """Neo4j scan/write adapter for graph node vectors."""

    def inventory_end_users(
        self, end_user_ids: Sequence[str]
    ) -> dict[str, int]: ...

    def scan_nodes(
        self,
        target: ReembedTarget,
        *,
        end_user_id: str,
        cursor: str | None = None,
        limit: int = SCAN_PAGE_SIZE,
    ) -> tuple[list[dict[str, Any]], str | None]: ...

    def update_node_embeddings(
        self,
        label: MemoryNodeType,
        vector_field: str,
        updates: Sequence[tuple[str, Sequence[float]]],
    ) -> int: ...


class ReembedRagStore(Protocol):
    """Elasticsearch adapter for the dedicated RAG memory index."""

    def inventory_end_users(
        self, end_user_ids: Sequence[str]
    ) -> dict[str, int]: ...

    def scan_messages(
        self,
        end_user_id: str,
        *,
        cursor: str | None = None,
        limit: int = SCAN_PAGE_SIZE,
    ) -> tuple[list[dict[str, Any]], str | None]: ...

    def update_embeddings(
        self,
        updates: Sequence[tuple[str, Sequence[float]]],
        dimension: int,
    ) -> tuple[int, int]: ...


class ReembedAlertReporter(Protocol):
    """Best-effort notification-center bridge for terminal job outcomes."""

    def report_failure(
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
        failed_at_ms: int,
    ) -> bool: ...

    def report_completion(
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
        completed_at_ms: int,
    ) -> bool: ...


__all__ = [
    "INVENTORY_CHUNK_SIZE",
    "JobSupersededError",
    "MarkFailedContext",
    "REEMBED_FANOUT_PAGE_SIZE",
    "REEMBED_TARGETS",
    "ReembedAlertReporter",
    "ReembedDegradeCache",
    "ReembedFinalizeOutcome",
    "ReembedJobSnapshot",
    "ReembedJobStore",
    "ReembedJobUserRow",
    "ReembedNodeStore",
    "ReembedRagStore",
    "ReembedStateStore",
    "ReembedTarget",
    "ReembedTaskResult",
    "ReembedWorkspaceMissingError",
    "SCAN_PAGE_SIZE",
    "ActiveReembedJob",
    "EndUserRebuildResult",
]
