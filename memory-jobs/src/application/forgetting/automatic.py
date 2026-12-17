"""Run the quota-triggered isolated/core/auxiliary forgetting cycle."""

import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

from src.application.outbox.enqueue import EnqueueOutboxEventsUseCase
from src.application.ports.automatic_forgetting import (
    AutomaticForgettingCoordination,
    AutomaticForgettingGraph,
    AutomaticForgettingQuota,
    AutomaticForgettingRepository,
)
from src.application.ports.outbox.outbox_write import OutboxEventDraft
from src.application.ports.shared.publishing import UnitPublisher
from src.application.ports.task_cache import TaskCache
from src.application.shared.background import BackgroundDispatchReport, BackgroundWorkResult

logger = logging.getLogger(__name__)
_BATCH = 50
_BUDGET_SECONDS = 1080


@dataclass(slots=True)
class _Cycle:
    initial_count: int
    target: int
    evaluated_at_ms: int
    scanned: int = 0
    isolated: int = 0
    fallback: int = 0
    auxiliary: int = 0
    types: Counter[str] = field(default_factory=Counter)
    auxiliary_types: Counter[str] = field(default_factory=Counter)
    core_exhausted: bool = False
    auxiliary_exhausted: bool = False


class AutomaticForgettingUseCases:
    def __init__(
        self,
        graph: AutomaticForgettingGraph,
        repository: AutomaticForgettingRepository,
        coordination: AutomaticForgettingCoordination,
        quota: AutomaticForgettingQuota,
        publisher: UnitPublisher,
        outbox: EnqueueOutboxEventsUseCase,
        cache: TaskCache,
    ) -> None:
        self._graph = graph
        self._repository = repository
        self._coordination = coordination
        self._quota = quota
        self._publisher = publisher
        self._outbox = outbox
        self._cache = cache

    def scan(self) -> BackgroundDispatchReport:
        recovered = self._coordination.recover_expired()
        for user_id in self._graph.recovery_users():
            self._coordination.enqueue(user_id)
        candidates = dispatched = skipped = failed = 0
        for user_id in self._coordination.candidates():
            candidates += 1
            token = uuid4().hex
            if not self._coordination.claim(user_id, token):
                skipped += 1
                continue
            try:
                self._publisher.publish_automatic_forgetting(
                    end_user_id=user_id, inflight_token=token
                )
            except Exception:
                self._coordination.finish(user_id, token, keep_candidate=True)
                failed += 1
                logger.exception("Automatic forgetting publish failed user=%s", user_id)
            else:
                dispatched += 1
        logger.info(
            "Automatic forgetting scan recovered=%s dispatched=%s failed=%s",
            recovered,
            dispatched,
            failed,
        )
        return BackgroundDispatchReport(candidates, dispatched, skipped, failed)

    def run(self, user_id: UUID, token: str) -> BackgroundWorkResult:
        uid = str(user_id)
        running = self._coordination.start(uid, token)
        if running is None:
            return BackgroundWorkResult("stale", {"end_user_id": uid})
        finished = False
        deadline = monotonic() + _BUDGET_SECONDS
        try:
            with self._coordination.write_lock(uid) as lock:

                def heartbeat() -> None:
                    if monotonic() >= deadline:
                        raise TimeoutError("Automatic forgetting execution budget exceeded")
                    lock.ensure_valid()
                    if not self._coordination.renew(uid, running):
                        raise RuntimeError("Automatic forgetting lease lost")

                self._repair(user_id, heartbeat)
                scope = self._repository.scope(user_id)
                if scope is None:
                    finished = self._coordination.finish(uid, running, keep_candidate=False)
                    return BackgroundWorkResult(
                        "skipped", {"end_user_id": uid, "reason": "not_found"}
                    )
                limit = self._memory_limit(scope.tenant_id)
                if limit <= 0:
                    finished = self._coordination.finish(uid, running, keep_candidate=False)
                    return BackgroundWorkResult(
                        "skipped", {"end_user_id": uid, "reason": "nonpositive_quota"}
                    )
                heartbeat()
                summary = self._cycle(uid, limit, scope.release_fraction, heartbeat)
                heartbeat()
                total_active = self._graph.total_active_count(uid)
                active_core = self._graph.active_core_count(uid)
                self._repository.update_memory_count(scope, total_active)
                # The API's count sync looks up quota again, including its tenant cache.
                current_limit = self._memory_limit(scope.tenant_id)
                heartbeat()
                finished = self._coordination.finish(
                    uid, running, keep_candidate=active_core > current_limit
                )
                try:
                    self._cache.invalidate(uid, str(scope.workspace_id))
                except Exception:
                    logger.exception("Automatic forgetting cache invalidation failed user=%s", uid)
                try:
                    self._repository.record_display_event(
                        user_id, token, summary["scanned_count"], summary["node_type_counts"]
                    )
                except Exception:
                    logger.exception("Automatic forgetting display sync failed user=%s", uid)
                return BackgroundWorkResult("success", {"end_user_id": uid, "result": summary})
        finally:
            if not finished:
                try:
                    self._coordination.finish(uid, running, keep_candidate=True)
                except Exception:
                    logger.exception("Automatic forgetting lease will expire user=%s", uid)

    def _memory_limit(self, tenant_id: UUID) -> float:
        limit = self._quota.memory_limit(tenant_id)
        if limit is None:
            raise ValueError("No automatic forgetting quota returned for tenant")
        return limit

    def _repair(self, user_id: UUID, heartbeat: Callable[[], None]) -> None:
        uid = str(user_id)
        while True:
            heartbeat()
            pending = self._graph.pending_deletions(uid, _BATCH)
            if not pending:
                return
            deleted = [event for event in pending if event.still_deleted]
            if len(deleted) != len(pending):
                logger.warning(
                    "Automatic forgetting repair skipped changed nodes user=%s count=%s",
                    uid,
                    len(pending) - len(deleted),
                )
            self._repository.audit(user_id, deleted)
            self._outbox.execute(
                [
                    OutboxEventDraft(event.event_id, event.label, event.node_id, "draft_delete")
                    for event in deleted
                ]
            )
            heartbeat()
            self._graph.acknowledge_deletions(uid, [event.event_id for event in pending])

    def _cycle(
        self, uid: str, limit: float, release_fraction: float, heartbeat: Callable[[], None]
    ) -> dict[str, Any]:
        evaluated_at_ms = int(datetime.now(UTC).timestamp() * 1000)
        active = self._graph.active_core_count(uid)
        target = max(int(limit * (1 - release_fraction)), 50)
        cycle = _Cycle(active, target, evaluated_at_ms)
        initial_auxiliary = 0
        final_auxiliary = 0
        auxiliary_budget = 0
        if active > limit:
            initial_auxiliary = self._graph.active_auxiliary_count(uid)
            budget = self._clean_core(cycle, uid, active - target, heartbeat, isolated=True)
            auxiliary_budget = initial_auxiliary if budget > 0 else 0
            while budget > 0:
                heartbeat()
                rows = self._graph.auxiliary_candidates(uid, min(_BATCH, budget))
                if not rows:
                    cycle.auxiliary_exhausted = True
                    break
                removed = self._delete(uid, rows, heartbeat, isolated=False)
                if not removed:
                    break
                cycle.auxiliary += len(removed)
                cycle.auxiliary_types.update(row["node_type"] for row in removed)
                budget = self._clean_core(cycle, uid, budget, heartbeat, isolated=True)
            if budget > 0:
                self._clean_core(cycle, uid, budget, heartbeat, isolated=False)
            final_auxiliary = self._graph.active_auxiliary_count(uid)

        final = self._graph.active_core_count(uid) if active > limit else active
        deleted = cycle.isolated + cycle.fallback
        remaining = max(0, final - target) if active > limit else 0
        no_candidate = remaining > 0 and deleted == 0 and cycle.core_exhausted
        return {
            "end_user_id": uid,
            "trigger": limit,
            "target": target,
            "protection_threshold": 10,
            "initial_count": active,
            "deleted": deleted,
            "scanned_count": cycle.scanned,
            "node_type_counts": dict(cycle.types),
            "isolated_deleted": cycle.isolated,
            "fallback_deleted": cycle.fallback,
            "net_active_change": active - final,
            "budget": remaining,
            "final_count": final,
            "no_candidate": no_candidate,
            "forget_no_candidate_runs": int(no_candidate),
            "auxiliary_active_count": initial_auxiliary,
            "auxiliary_budget": auxiliary_budget,
            "auxiliary_deleted": cycle.auxiliary,
            "auxiliary_remaining_budget": max(auxiliary_budget - cycle.auxiliary, 0),
            "auxiliary_final_count": final_auxiliary,
            "auxiliary_exhausted": cycle.auxiliary_exhausted,
            "auxiliary_node_type_counts": dict(cycle.auxiliary_types),
            "release_ratio": deleted / active if active else 0.0,
        }

    def _clean_core(
        self,
        cycle: _Cycle,
        uid: str,
        budget: int,
        heartbeat: Callable[[], None],
        *,
        isolated: bool,
    ) -> int:
        if budget <= 0:
            return budget
        while budget > 0:
            heartbeat()
            rows = self._graph.core_candidates(
                uid, min(_BATCH, budget), cycle.evaluated_at_ms, isolated=isolated
            )
            if not rows:
                if not isolated:
                    cycle.core_exhausted = True
                break
            cycle.scanned += len(rows)
            removed = self._delete(uid, rows, heartbeat, isolated=isolated)
            if isolated:
                cycle.isolated += len(removed)
            else:
                cycle.fallback += len(removed)
            cycle.types.update(row["node_type"] for row in removed)
            budget -= len(removed)
            if len(removed) < len(rows):
                break
        return max(0, self._graph.active_core_count(uid) - cycle.target)

    def _delete(
        self, uid: str, rows: list[dict[str, Any]], heartbeat: Callable[[], None], *, isolated: bool
    ) -> list[dict[str, Any]]:
        heartbeat()
        deleted_ids = set(self._graph.soft_delete(uid, rows, isolated=isolated))
        self._repair(UUID(uid), heartbeat)
        return [row for row in rows if row["element_id"] in deleted_ids]
