"""Scan draft end users and clean one user per unit."""

from __future__ import annotations

import logging
from uuid import UUID

from src.application.ports.draft_data import (
    DraftDataCoordination,
    DraftDataGraphCleaner,
    DraftDataRepository,
)
from src.application.ports.shared.publishing import UnitPublisher
from src.application.shared.background import (
    BackgroundDispatchReport,
    BackgroundWorkResult,
)

logger = logging.getLogger(__name__)
_PAGE_SIZE = 500


class DraftDataCleanUseCases:
    def __init__(
        self,
        repository: DraftDataRepository,
        graph: DraftDataGraphCleaner,
        coordination: DraftDataCoordination,
        publisher: UnitPublisher,
        *,
        page_size: int = _PAGE_SIZE,
    ) -> None:
        if (
            not isinstance(page_size, int)
            or isinstance(page_size, bool)
            or page_size <= 0
        ):
            raise ValueError("page_size must be a positive integer")
        self._repository = repository
        self._graph = graph
        self._coordination = coordination
        self._publisher = publisher
        self._page_size = page_size

    def scan(self) -> BackgroundDispatchReport:
        candidates = dispatched = failed = 0
        after: UUID | None = None
        while page := self._repository.candidate_page(after, self._page_size):
            for end_user_id in page:
                candidates += 1
                try:
                    self._publisher.publish_draft_data_clean(end_user_id=str(end_user_id))
                    dispatched += 1
                except Exception:
                    failed += 1
                    logger.exception(
                        "draft data clean dispatch failed end_user_id=%s",
                        end_user_id,
                    )
            after = page[-1]
        report = BackgroundDispatchReport(candidates, dispatched, 0, failed)
        logger.info("Draft data clean scan completed report=%s", report)
        return report

    def clean(self, end_user_id: UUID) -> BackgroundWorkResult:
        uid = str(end_user_id)
        # Preserve the legacy cleanup invariant: deactivate PostgreSQL first.
        # Graph cleanup is best effort afterwards, so a Neo4j or outbox failure
        # must never leave this user active again.
        deactivated = self._repository.deactivate_candidate(end_user_id)
        try:
            lock = self._coordination.write_lock(uid)
            if not lock.acquire():
                raise RuntimeError(f"Get redis lock timeout: memory_write:{uid}")
            try:
                lock.ensure_valid()
                deleted_nodes = self._graph.delete_end_user_nodes(
                    uid, ensure_lock=lock.ensure_valid
                )
            finally:
                try:
                    lock.release()
                except Exception:
                    logger.warning(
                        "Draft data clean write lock release failed: end_user_id=%s",
                        uid,
                        exc_info=True,
                    )
        except Exception as exc:
            logger.exception(
                "Draft data clean graph delete failed end_user_id=%s", uid
            )
            return BackgroundWorkResult(
                "FAILURE",
                {
                    "end_user_id": uid,
                    "pg_deleted": int(deactivated),
                    "neo4j_deleted": 0,
                    "neo4j_deleted_nodes": 0,
                    "neo4j_failed": 1,
                    "error": str(exc),
                },
            )
        logger.info(
            "Draft data clean completed end_user_id=%s pg_deleted=%s deleted_nodes=%s",
            uid,
            deactivated,
            deleted_nodes,
        )
        return BackgroundWorkResult(
            "SUCCESS",
            {
                "end_user_id": uid,
                "pg_deleted": int(deactivated),
                "neo4j_deleted": 1,
                "neo4j_deleted_nodes": deleted_nodes,
                "neo4j_failed": 0,
            },
        )
