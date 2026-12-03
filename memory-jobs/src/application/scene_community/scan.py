"""Dispatch one scheduled batch per pending user, using the original keyset scan."""

from __future__ import annotations

import logging
from uuid import UUID

from billiard.exceptions import SoftTimeLimitExceeded

from src.application.ports.scene_community import (
    SceneCommunityConfiguration,
    SceneCommunityLocks,
    SceneCommunityStorage,
)
from src.application.ports.shared.publishing import Priority, UnitPublisher
from src.application.scene_community.dto import SceneCommunityScanReport

logger = logging.getLogger(__name__)


class ScanSceneCommunityPendingUseCase:
    def __init__(
        self,
        *,
        storage: SceneCommunityStorage,
        configuration: SceneCommunityConfiguration,
        locks: SceneCommunityLocks,
        publisher: UnitPublisher,
    ) -> None:
        self._storage = storage
        self._configuration = configuration
        self._locks = locks
        self._publisher = publisher

    def execute(self) -> SceneCommunityScanReport:
        lock = self._locks.pending_scan()
        stats = SceneCommunityScanReport()
        if not lock.acquire():
            logger.info("[SceneCommunity] scheduled scan skipped: reason=lock_held")
            stats.skipped_due_to_lock = True
            return stats
        scan_error: BaseException | None = None
        try:
            cursor = ""
            while True:
                lock.ensure_valid()
                user_ids = self._storage.list_pending_user_ids(cursor)
                if not user_ids:
                    break
                stats.pages += 1
                stats.candidates += len(user_ids)
                user_uuids = {}
                for end_user_id in user_ids:
                    try:
                        user_uuids[end_user_id] = UUID(end_user_id)
                    except ValueError:
                        stats.skipped += 1
                        logger.warning(
                            "[SceneCommunity] invalid end-user ID in pending scan: user=%s",
                            end_user_id,
                        )
                active_user_ids = self._configuration.filter_existing_ids(list(user_uuids.values()))
                for end_user_id, user_uuid in user_uuids.items():
                    if str(user_uuid) not in active_user_ids:
                        stats.skipped += 1
                        continue
                    lock.ensure_valid()
                    try:
                        self._publisher.publish_scene_community(
                            end_user_id=end_user_id,
                            trigger="scheduled",
                            priority=Priority.BACKGROUND,
                        )
                    except SoftTimeLimitExceeded:
                        raise
                    except Exception:
                        stats.dispatch_failed += 1
                        logger.exception(
                            "[SceneCommunity] scheduled dispatch failed: user=%s", end_user_id
                        )
                    else:
                        stats.dispatched += 1
                cursor = user_ids[-1]
        except BaseException as exc:
            scan_error = exc
            raise
        finally:
            lock.release()
            if scan_error is None:
                logger.info("[SceneCommunity] scheduled scan completed: %s", stats)
            else:
                logger.warning(
                    "[SceneCommunity] scheduled scan aborted: error_type=%s stats=%s",
                    type(scan_error).__name__,
                    stats,
                )
        return stats
