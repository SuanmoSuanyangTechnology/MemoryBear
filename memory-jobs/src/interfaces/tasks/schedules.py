"""Single management point for periodic tasks (Celery beat).

Every recurring task in this service is declared in :func:`periodic_tasks` —
the one place to add, change or disable a schedule. ``src/tasks/__init__.py``
renders those declarations into ``celery_app.conf.beat_schedule`` through
:func:`build_beat_schedule`; nothing else writes beat entries.

Rules for a new periodic task:

1. Declare it in :func:`periodic_tasks` with a unique ``key`` and a ``priority``
   (sweeps are ``BACKGROUND``). Omit ``enabled`` for unconditional schedules.
2. Keep it dispatch-only when it fans work out: the queued unit carries the
   real work, so a missed sweep needs no replay and ``expires`` can drop it.
3. It routes to this service's own queue (``DEFAULT_BEAT_QUEUE``); beat only
   publishes, workers on that queue execute.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from celery.schedules import BaseSchedule, crontab, schedstate, schedule
from task_bridge.field_backfill.publishing import SWEEP_LIMIT, SWEEP_QUEUE, broker_depth
from task_bridge.mem_router import QueueName, TaskName, TaskPriority

from src.bootstrap import get_settings
from src.config import JobsSettings
from src.extensions import extension_periodic, load_extensions

logger = logging.getLogger(__name__)


class BackfillSchedule(schedule):
    def is_due(self, last_run_at):
        due = super().is_due(last_run_at)
        if due.is_due:
            # Redis broker 不会主动删除过期消息，扫描 worker 离线时限制 Beat 的积压。
            try:
                if broker_depth(self.app, SWEEP_QUEUE) >= SWEEP_LIMIT:
                    return schedstate(False, 5)
            except Exception as exc:
                logger.warning("Backfill Beat probe deferred (%s)", type(exc).__name__)
                return schedstate(False, 5)
        return due


#: Beat only publishes; every entry therefore lands on this service's queue.
DEFAULT_BEAT_QUEUE = QueueName.MEMORY_JOBS


@dataclass(frozen=True, slots=True)
class PeriodicTask:
    """One declared beat entry, rendered into Celery's dict shape on demand."""

    key: str
    task: str
    schedule: BaseSchedule | float | int | timedelta
    enabled: bool = True
    #: Seconds after which a queued-but-unconsumed message is dropped. Safe for
    #: sweeping tasks: the next run re-enumerates everything anyway.
    expires: int | None = None
    queue: str = DEFAULT_BEAT_QUEUE.value
    #: Broker priority of the scheduled message itself (and, for dispatch-only
    #: tasks, the default their units should use). Sweeps belong at BACKGROUND.
    priority: int = TaskPriority.NORMAL

    def celery_entry(self) -> dict[str, Any]:
        options: dict[str, Any] = {
            "queue": self.queue,
            "priority": int(self.priority),
        }
        if self.expires is not None:
            options["expires"] = self.expires
        return {"task": self.task, "schedule": self.schedule, "options": options}


def periodic_tasks(settings: JobsSettings | None = None) -> tuple[PeriodicTask, ...]:
    """Every periodic task of this service, in registration order.

    Adding a periodic task means adding exactly one entry here.
    """

    settings = settings or get_settings()
    open_build = (
        PeriodicTask(
            key="dispatch-field-backfill",
            task=TaskName.FIELD_BACKFILL_DISPATCH.value,
            schedule=BackfillSchedule(5),
            queue=SWEEP_QUEUE,
            enabled=settings.field_backfill_enabled,
            priority=TaskPriority.BACKGROUND,
            expires=5,
        ),
        PeriodicTask(
            key="scan-scene-summary-idle",
            task=TaskName.SCENE_SUMMARY_SCAN_IDLE.value,
            schedule=300.0,
            queue=QueueName.MEMORY_SWEEP.value,
            enabled=settings.scene_summary_scan_enabled,
            priority=TaskPriority.BACKGROUND,
            expires=55,
        ),
        PeriodicTask(
            key="scan-forget-candidates",
            task=TaskName.FORGETTING_SCAN.value,
            schedule=timedelta(minutes=settings.forget_scan_interval_minutes),
            queue=QueueName.MEMORY_SWEEP.value,
            priority=TaskPriority.BACKGROUND,
        ),
        PeriodicTask(
            key="run-gds-topology-score",
            task=TaskName.GDS_TOPOLOGY_SCAN.value,
            schedule=timedelta(minutes=settings.gds_topology_scan_interval_minutes),
            # Previously enabled unconditionally, with no expires or arguments.
            queue=QueueName.MEMORY_SWEEP.value,
            priority=TaskPriority.BACKGROUND,
        ),
        PeriodicTask(
            key="scan-workspace-statistics-snapshots",
            task=TaskName.WORKSPACE_STATISTICS_SCAN.value,
            schedule=crontab(
                hour=settings.workspace_statistics_scan_hour,
                minute=settings.workspace_statistics_scan_minute,
            ),
            queue=QueueName.MEMORY_SWEEP.value,
            priority=TaskPriority.BACKGROUND,
        ),
        PeriodicTask(
            key="refresh-user-tags",
            task=TaskName.USER_TAGS_SCAN.value,
            schedule=crontab(
                hour=settings.user_tag_refresh_hour,
                minute=settings.user_tag_refresh_minute,
            ),
            queue=QueueName.MEMORY_SWEEP.value,
            priority=TaskPriority.BACKGROUND,
        ),
        PeriodicTask(
            key="scan-expired-end-users",
            task=TaskName.EXPIRED_END_USER_SCAN.value,
            schedule=crontab(
                hour=settings.expired_end_user_scan_hour,
                minute=settings.expired_end_user_scan_minute,
            ),
            enabled=settings.expired_end_user_scan_enabled,
            # A stale daily sweep is superseded by the next run.
            expires=3600,
            queue=QueueName.MEMORY_SWEEP.value,
            priority=TaskPriority.BACKGROUND,
        ),
        # Draft end-user cleanup, taken over from the API's ``draft-data-clean``
        # beat entry. The sweep only enumerates active end users linked to a
        # hosting user and dispatches one unit per user; the unit deactivates
        # PostgreSQL first and then deletes graph nodes best-effort.
        PeriodicTask(
            key="draft-data-clean",
            task=TaskName.DRAFT_DATA_SCAN.value,
            schedule=crontab(hour=settings.draft_data_clean_hour, minute=0),
            enabled=settings.draft_data_clean_enabled,
            # A stale daily sweep is superseded by the next run.
            expires=3600,
            queue=QueueName.MEMORY_SWEEP.value,
            priority=TaskPriority.BACKGROUND,
        ),
        PeriodicTask(
            key="write-all-workspaces-memory",
            task=TaskName.MEMORY_INCREMENT_WRITE_ALL_WORKSPACES.value,
            schedule=crontab(
                hour=settings.memory_increment_hour,
                minute=settings.memory_increment_minute,
            ),
            priority=TaskPriority.BACKGROUND,
        ),
        # Nightly sweep for stale insight/summary caches, taken over from the
        # API's ``regenerate-memory-cache`` entry. That entry is still live on
        # this branch, so both scanners fire at the same hour until its removal
        # lands; they share the ``insight_summary_cache:inflight:*`` lock, and
        # ``JOBS_PROFILE_CACHE_SCAN_ENABLED=false`` leaves the API as the only
        # scanner meanwhile. Same hour/minute and freshness window env names
        # (UTC, matching ``celery_app``'s timezone).
        PeriodicTask(
            key="profile-cache-scan",
            task=TaskName.PROFILE_CACHE_SCAN.value,
            schedule=crontab(
                hour=settings.memory_cache_regeneration_hour,
                minute=settings.memory_cache_regeneration_minute,
            ),
            enabled=settings.profile_cache_scan_enabled,
            expires=3600,
            # The sweep must never delay a user-triggered refresh.
            priority=TaskPriority.BACKGROUND,
        ),
        PeriodicTask(
            key="scan-emotion-stats",
            task=TaskName.EMOTION_STATS_SCAN.value,
            schedule=crontab(hour=17, minute=0),  # 01:00 Beijing time
            queue=QueueName.MEMORY_SWEEP.value,
            priority=TaskPriority.BACKGROUND,
        ),
        PeriodicTask(
            key="scan-implicit-emotions-storage",
            task=TaskName.IMPLICIT_EMOTIONS_SCAN.value,
            schedule=crontab(
                hour=settings.implicit_emotions_update_hour,
                minute=settings.implicit_emotions_update_minute,
            ),
            queue=QueueName.MEMORY_SWEEP.value,
            priority=TaskPriority.BACKGROUND,
        ),
        PeriodicTask(
            key="scene-community-scan-pending",
            task=TaskName.SCENE_COMMUNITY_SCAN_PENDING.value,
            schedule=crontab(
                hour=settings.scene_community_scan_hour_utc,
                minute=settings.scene_community_scan_minute_utc,
            ),
            enabled=settings.scene_community_scan_enabled,
            queue=QueueName.MEMORY_SWEEP.value,
            priority=TaskPriority.BACKGROUND,
        ),
        PeriodicTask(
            key="metadata-migration-scan",
            task=TaskName.METADATA_MIGRATION_SCAN.value,
            schedule=timedelta(minutes=settings.metadata_migration_interval_minutes),
            enabled=settings.metadata_migration_enabled,
            expires=3600,
            priority=TaskPriority.BACKGROUND,
        ),
        PeriodicTask(
            key="admission-recover",
            task=TaskName.ADMISSION_RECOVER.value,
            schedule=settings.admission_recover_interval_seconds,
            enabled=settings.admission_recover_enabled,
            # A missed sweep only means the next one sees the same state, so a
            # backlog entry can be dropped instead of run late.
            expires=settings.admission_recover_interval_seconds * 2,
            # The dispatch units must not queue behind the work they wake.
            queue=QueueName.MEMORY_ADMISSION.value,
            priority=TaskPriority.BACKGROUND,
        ),
        # Fallback write sweep, taken over from the API's ``flush-conversation``
        # beat entry. It only enumerates conversations whose write cursor is
        # behind and admits their graph writes through the dispatch admission;
        # the admitted units run the memory-jobs graph-write task, so this
        # entry gets its own light queue instead of the LLM-bound graph queue.
        PeriodicTask(
            key="flush-conversation",
            task=TaskName.FLUSH_CONVERSATION.value,
            schedule=settings.flush_conversation_interval_seconds,
            enabled=settings.flush_conversation_enabled,
            # The next run re-enumerates everything; a backlog entry is stale.
            expires=settings.flush_conversation_expires_seconds,
            queue=QueueName.MEMORY_SWEEP.value,
            priority=TaskPriority.BACKGROUND,
        ),
        # Storage-outbox projection, taken over from the API's
        # ``scan-outbox-projection`` beat entry. The PostgreSQL lease keeps
        # the two services from projecting the same row twice.
        PeriodicTask(
            key="outbox-projection",
            task=TaskName.OUTBOX_PROJECTION.value,
            schedule=settings.outbox_scan_interval_seconds,
            enabled=settings.outbox_projection_enabled,
            # The next run re-enumerates the outbox, so a backlog entry may be
            # dropped instead of run late.
            expires=settings.outbox_scan_interval_seconds,
            # Projection owns a dedicated worker: it must not wait behind the
            # memory work it is only weakly related to.
            queue=QueueName.MEMORY_PROJECTION.value,
            priority=TaskPriority.BACKGROUND,
        ),
        # Daily retention cleanup, taken over from the API's ``cleanup-outbox``
        # entry. It shares the rollout switch with the projection loop: enabling
        # one without the other would either grow the table forever or delete
        # rows another service still depends on.
        PeriodicTask(
            key="outbox-cleanup",
            task=TaskName.OUTBOX_CLEANUP.value,
            schedule=crontab(hour=settings.outbox_cleanup_hour, minute=0),
            enabled=settings.outbox_projection_enabled,
            expires=3600,
            # Same dedicated projection worker as the scan.
            queue=QueueName.MEMORY_PROJECTION.value,
            priority=TaskPriority.BACKGROUND,
        ),
        # Re-embed reconciling, taken over from the API's ``scan-reembed-jobs``
        # beat entry: finalize completed jobs and re-dispatch lost/dead ones.
        # The 5-minute period stays below the heartbeat TTL so a dead driver is
        # noticed promptly; a missed sweep is superseded by the next one.
        PeriodicTask(
            key="scan-reembed-jobs",
            task=TaskName.REEMBED_SCAN.value,
            schedule=timedelta(minutes=5),
            expires=270,
            queue=QueueName.MEMORY_SWEEP.value,
            priority=TaskPriority.BACKGROUND,
        ),
    )
    # Extension entries carry their own queue and enable switch; the open build
    # contributes none and never imports the package.
    return open_build + extension_periodic(load_extensions(settings))


def build_beat_schedule(settings: JobsSettings | None = None) -> dict[str, dict[str, Any]]:
    """Render the enabled declarations into ``celery_app.conf.beat_schedule``."""

    settings = settings or get_settings()
    return {entry.key: entry.celery_entry() for entry in periodic_tasks(settings) if entry.enabled}
