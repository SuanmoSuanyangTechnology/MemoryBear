"""Original task orchestration over the synchronous SceneCommunity ports."""

from __future__ import annotations

import logging
import time

from billiard.exceptions import SoftTimeLimitExceeded

from src.application.ports.scene_community import (
    SceneCommunityConfiguration,
    SceneCommunityDisplay,
    SceneCommunityLocks,
    SceneCommunityResources,
    SceneCommunityStorage,
    SceneLock,
)
from src.application.ports.shared.publishing import Priority, UnitPublisher
from src.application.ports.shared.scene_models import SceneModels
from src.application.scene_community.dto import SceneCommunityResult
from src.application.scene_community.incremental import SceneCommunityIncrementalService

logger = logging.getLogger(__name__)


class RunSceneCommunityIncrementalUseCase:
    def __init__(
        self,
        *,
        configuration: SceneCommunityConfiguration,
        locks: SceneCommunityLocks,
        storage: SceneCommunityStorage,
        models: SceneModels,
        resources: SceneCommunityResources,
        display: SceneCommunityDisplay,
        publisher: UnitPublisher,
    ) -> None:
        self._configuration = configuration
        self._locks = locks
        self._storage = storage
        self._models = models
        self._resources = resources
        self._display = display
        self._publisher = publisher

    def _acquire_owner_lock(self, original_id: str) -> tuple[str, SceneLock]:
        candidate_id = original_id
        while True:
            effective_id = self._configuration.resolve_owner(candidate_id)
            lock = self._locks.user_write(effective_id)
            if not lock.acquire():
                raise RuntimeError(f"Get redis lock timeout: memory_write:{effective_id}")
            try:
                confirmed_id = self._configuration.resolve_owner(candidate_id)
            except Exception:
                lock.release()
                raise
            if confirmed_id == effective_id:
                return effective_id, lock
            lock.release()
            candidate_id = confirmed_id

    def execute(self, end_user_id: str, *, trigger: str = "threshold") -> SceneCommunityResult:
        started_at = time.monotonic()
        stage = "acquire_lock"
        write_lock = None
        try:
            end_user_id, write_lock = self._acquire_owner_lock(end_user_id)
            stage = "load_config"
            config = self._configuration.load(end_user_id)
            if config is None:
                logger.info(
                    "[SceneCommunity] incremental task skipped: user=%s "
                    "reason=inactive_or_missing_end_user",
                    end_user_id,
                )
                return SceneCommunityResult(
                    {
                        "status": "skipped",
                        "reason": "inactive_or_missing_end_user",
                        "dispatch_next": False,
                    }
                )
            stage = "run_incremental"
            result = SceneCommunityIncrementalService(
                writer=self._storage,
                memory_config=config,
                models=self._models,
                resources=self._resources,
            ).run(end_user_id, trigger=trigger)
            result["config_id"] = str(config.config_id)
            result["batch_trigger_count_snapshot"] = config.batch_trigger_count
            result["candidate_community_limit_snapshot"] = config.candidate_community_limit
            result["compare_all_same_category_communities_snapshot"] = (
                config.compare_all_same_category_communities
            )
            if result["status"] == "success":
                stage = "display_event"
                try:
                    self._display.save(end_user_id, result)
                except SoftTimeLimitExceeded:
                    raise
                except Exception:
                    logger.exception(
                        "[SceneCommunity] display event failed: user=%s trigger=%s",
                        end_user_id,
                        trigger,
                    )
            if result["dispatch_next"]:
                stage = "dispatch_next"
                try:
                    next_task_id = self._publisher.publish_scene_community(
                        end_user_id=end_user_id, trigger="threshold", priority=Priority.NORMAL
                    )
                except SoftTimeLimitExceeded:
                    raise
                except Exception:
                    result["next_dispatch_failed"] = True
                    logger.exception(
                        "[SceneCommunity] continuation dispatch failed: user=%s trigger=%s",
                        end_user_id,
                        trigger,
                    )
                else:
                    result["next_task_id"] = next_task_id
            logger.info(
                "[SceneCommunity] incremental task completed: user=%s trigger=%s status=%s "
                "reason=%s processed=%s communities=%s remaining=%s config=%s "
                "dispatch_next=%s elapsed_ms=%s",
                end_user_id,
                trigger,
                result["status"],
                result.get("reason"),
                result.get("processed"),
                result.get("community_count"),
                result.get("remaining_inactive_count", result.get("inactive_count")),
                result.get("config_id"),
                bool(result.get("next_task_id")),
                int((time.monotonic() - started_at) * 1000),
            )
            return SceneCommunityResult(result)
        except Exception as exc:
            logger.error(
                "[SceneCommunity] incremental task failed: user=%s trigger=%s stage=%s "
                "error_type=%s elapsed_ms=%s",
                end_user_id,
                trigger,
                stage,
                type(exc).__name__,
                int((time.monotonic() - started_at) * 1000),
            )
            raise
        finally:
            if write_lock is not None:
                write_lock.release()
