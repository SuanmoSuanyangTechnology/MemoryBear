"""Scan expired temporary identities and soft-delete one user per unit."""

from __future__ import annotations

import logging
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
from src.domain.shared.clock import utc_now_naive

logger = logging.getLogger(__name__)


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
        now = utc_now_naive()
        candidates = (
            (str(end_user_id), None)
            for end_user_id in self._repository.expired_temporary_ids(now)
        )
        report = dispatch_users(candidates, self._coordination, self._publish)
        logger.info("Expired end user scan completed report=%s", report)
        return report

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
                now = utc_now_naive()
                if not self._repository.is_expired_temporary(end_user_id, now):
                    return BackgroundWorkResult(
                        "skipped", {"end_user_id": uid, "reason": "not_expired"}
                    )
                if not self._repository.soft_delete(end_user_id):
                    raise RuntimeError("EndUser was no longer active during soft delete")
            finally:
                lock.release()
        finally:
            release_reservation(self._coordination, uid, running)
        logger.info("Expired end user soft deleted: end_user_id=%s", uid)
        return BackgroundWorkResult("success", {"end_user_id": uid})
