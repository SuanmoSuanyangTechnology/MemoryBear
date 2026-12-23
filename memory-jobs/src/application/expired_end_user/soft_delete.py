"""Scan expired temporary identities and soft-delete one user per unit."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import datetime
from uuid import UUID

from src.application.ports.expired_end_user import (
    ExpiredEndUserCoordination,
    ExpiredEndUserRepository,
)
from src.application.ports.shared.publishing import UnitPublisher
from src.application.shared.background import (
    BackgroundDispatchReport,
    BackgroundWorkResult,
    dispatch_users,
    release_reservation,
)

logger = logging.getLogger(__name__)
_PAGE_SIZE = 500


class ExpiredEndUserUseCases:
    def __init__(
        self,
        repository: ExpiredEndUserRepository,
        coordination: ExpiredEndUserCoordination,
        publisher: UnitPublisher,
    ) -> None:
        self._repository = repository
        self._coordination = coordination
        self._publisher = publisher

    def scan(self) -> BackgroundDispatchReport:
        report = dispatch_users(self._candidates(), self._coordination, self._publish)
        logger.info("Expired end user scan completed report=%s", report)
        return report

    def _candidates(self) -> Iterator[tuple[str, None]]:
        after: tuple[datetime, UUID] | None = None
        while page := self._repository.expired_temporary_page(after, _PAGE_SIZE):
            for end_user_id, _write_time in page:
                yield str(end_user_id), None
            last_id, last_write_time = page[-1]
            after = (last_write_time, last_id)
            if len(page) < _PAGE_SIZE:
                break

    def _publish(
        self, user_id: str, workspace_id: str | None, token: str, dispatch_index: int
    ) -> None:
        del workspace_id, dispatch_index
        self._publisher.publish_expired_end_user_delete(
            end_user_id=user_id, inflight_token=token
        )

    def delete(self, end_user_id: UUID, inflight_token: str) -> BackgroundWorkResult:
        uid = str(end_user_id)
        running = self._coordination.start(uid, inflight_token)
        if running is None:
            return BackgroundWorkResult("stale", {"end_user_id": uid})
        try:
            lock = self._coordination.write_lock(uid)
            if not lock.acquire():
                raise RuntimeError(f"Get redis lock timeout: memory_write:{uid}")
            try:
                # The lease can be lost mid-wait; never write without it.
                lock.ensure_valid()
                if not self._repository.soft_delete_expired(end_user_id):
                    return BackgroundWorkResult(
                        "skipped", {"end_user_id": uid, "reason": "not_expired"}
                    )
            finally:
                try:
                    lock.release()
                except Exception:
                    logger.warning(
                        "Expired end user write lock release failed: end_user_id=%s",
                        uid,
                        exc_info=True,
                    )
        finally:
            release_reservation(self._coordination, uid, running)
        logger.info("Expired end user soft deleted: end_user_id=%s", uid)
        return BackgroundWorkResult("success", {"end_user_id": uid})
