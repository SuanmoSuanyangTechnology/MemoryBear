"""The inbound job registry: contract name -> application handler.

One entry per task this worker owns. The name comes from
``task_bridge.mem_router.TaskName`` — the contract memory-profile publishes
with — and the handler is built lazily from the composition root, so importing
this module touches no connection, driver or broker.

Adding a job means writing its handler under ``src/application/jobs`` and adding
exactly one entry here. ``celery_adapter`` renders the entries into Celery
tasks; another executor's adapter would read the same table.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from task_bridge.mem_router import TaskName

from src.application.jobs import (
    DispatchAdmissionJob,
    DoMetadataMigrationJob,
    FanOutWorkspaceJob,
    FastWriteJob,
    FlushConversationJob,
    GenerateInterestDistributionJob,
    GenerateProfileCacheJob,
    OutboxCleanupJob,
    OutboxProjectionJob,
    PingJob,
    PrewarmInterestDistributionsJob,
    RagWriteJob,
    RecoverAdmissionsJob,
    ScanMetadataMigrationJob,
    ScanProfileCachesJob,
    WriteGraphJob,
)
from src.application.jobs.ai_personality import ExtractPersonalityJob, ScanPersonalityJob
from src.application.jobs.automatic_forgetting import RunAutomaticForgettingJob
from src.application.jobs.background import ScanBackgroundJob
from src.application.jobs.conversation_detail_generate import GenerateConversationDetailJob
from src.application.jobs.draft_data import CleanDraftDataJob
from src.application.jobs.emotion_stats import ScanEmotionStatsJob, SyncEmotionStatsForUserJob
from src.application.jobs.emotion_suggestions_generate import GenerateEmotionSuggestionsJob
from src.application.jobs.expired_end_user import DeleteExpiredEndUserJob
from src.application.jobs.field_backfill import FieldBackfillDispatchJob, FieldBackfillExecuteJob
from src.application.jobs.forgetting_trigger import TriggerForgettingJob
from src.application.jobs.gds_topology import ComputeGdsTopologyJob, ScanGdsTopologyJob
from src.application.jobs.implicit_emotions import (
    InitializeImplicitEmotionsJob,
    RefreshImplicitEmotionsJob,
)
from src.application.jobs.memory_increment import WriteAllWorkspacesMemoryJob, WriteTotalMemoryJob
from src.application.jobs.prediction_report import PredictionPdfJob
from src.application.jobs.rag_profile_generate import GenerateRAGProfileJob
from src.application.jobs.reembed import (
    ProcessReembedEndUserJob,
    RunReembedJobJob,
    ScanReembedJobsJob,
)
from src.application.jobs.scene_community import (
    RunSceneCommunityIncrementalJob,
    ScanSceneCommunityPendingJob,
)
from src.application.jobs.scene_summary import GenerateSceneSummaryJob, ScanSceneSummaryIdleJob
from src.application.jobs.user_tags import RefreshUserTagsJob
from src.application.jobs.workspace_statistics import (
    RefreshWorkspaceSnapshot,
    ScanWorkspaceStatistics,
)
from src.application.outbox.cleanup import (
    CLEANUP_TIME_MARGIN_SECONDS,
    MAX_CLEANUP_SECONDS,
)
from src.application.ports.jobs import JobHandler, JobSpec
from src.application.ports.write.memory_config import MemoryConfigRejected
from src.application.write.rag.rag_job import RagWriteRejected
from src.composition import get_container
from src.extensions import extension_jobs, load_extensions
from src.interfaces.tasks.emotion_stats import run_emotion_sync
from src.interfaces.tasks.serialization import serialize
from src.interfaces.tasks.workspace_statistics import run_snapshot
from src.runtime import get_runtime


def _run_with_own_result(task: Any, handler: JobHandler, payload: dict) -> dict:
    # Preserve the original result fields, including responses that omit task_id.
    return serialize(handler.handle(payload, attempt_token=str(task.request.id or "")))


def _keyword_payload(*args: Any, **kwargs: Any) -> dict[str, Any]:
    if args:
        raise TypeError("this job accepts keyword arguments only")
    return kwargs


@dataclass(frozen=True, slots=True)
class TaskRetryPolicy:
    """Per-registration transport policy; absent means the existing JobSpec defaults."""

    autoretry_for: tuple[type[Exception], ...]
    max_retries: int
    backoff: bool = False
    jitter: bool = True
    backoff_max: int = 600
    #: Deterministic failures that must not spend a retry even though
    #: ``autoretry_for`` covers their base class (e.g. broad ``Exception``).
    dont_autoretry_for: tuple[type[Exception], ...] = ()


@dataclass(frozen=True, slots=True)
class JobRegistration:
    """One job's wire name, execution policy and lazy handler factory."""

    name: str
    #: Declared on the handler class so the adapter can read it without
    #: building the handler's dependencies.
    spec: JobSpec
    build: Callable[[], JobHandler]
    #: Per-registration budgets must not change other jobs' process defaults.
    time_limit: int | None = None
    soft_time_limit: int | None = None
    #: The callable's signature defines producer and worker argument binding.
    bind_payload: Callable[..., dict[str, Any]] = _keyword_payload
    retry_policy: TaskRetryPolicy | None = None
    # Override for attempts that must carry updated arguments across a Celery retry.
    run_attempt: Callable[..., dict[str, Any]] | None = None


def _container() -> Any:
    """Keep the container lookup behind one name (tests patch it)."""

    return get_container()


JOBS: tuple[JobRegistration, ...] = (
    # 字段回填注册：绑定 Dispatch 和 Execute 两种 Celery 任务的资源规格、参数及业务入口。
    JobRegistration(
        name=TaskName.FIELD_BACKFILL_DISPATCH.value,
        spec=FieldBackfillDispatchJob.spec,
        build=lambda: FieldBackfillDispatchJob(_container().field_backfill.dispatch),
        bind_payload=FieldBackfillDispatchJob.bind_payload,
    ),
    JobRegistration(
        name=TaskName.FIELD_BACKFILL_EXECUTE.value,
        spec=FieldBackfillExecuteJob.spec,
        build=lambda: FieldBackfillExecuteJob(_container().field_backfill.execute),
        bind_payload=FieldBackfillExecuteJob.bind_payload,
    ),
    JobRegistration(
        name=TaskName.SCENE_SUMMARY_GENERATE.value,
        spec=GenerateSceneSummaryJob.spec,
        build=lambda: GenerateSceneSummaryJob(_container().scene_summary.generate()),
        bind_payload=GenerateSceneSummaryJob.bind_payload,
        time_limit=3600,
        soft_time_limit=3000,
        retry_policy=TaskRetryPolicy((Exception,), 3, backoff=True),
    ),
    JobRegistration(
        name=TaskName.SCENE_SUMMARY_SCAN_IDLE.value,
        spec=ScanSceneSummaryIdleJob.spec,
        build=lambda: ScanSceneSummaryIdleJob(_container().scene_summary.scan()),
        bind_payload=ScanSceneSummaryIdleJob.bind_payload,
        time_limit=3600,
        soft_time_limit=3000,
        retry_policy=TaskRetryPolicy((), 0),
    ),
    JobRegistration(
        name=TaskName.GDS_TOPOLOGY_SCAN.value,
        spec=ScanGdsTopologyJob.spec,
        build=lambda: ScanGdsTopologyJob(_container().gds_topology.scan()),
        # The API's original global budget was fixed, independent of JOBS_*.
        time_limit=3600,
        soft_time_limit=3000,
        bind_payload=ScanGdsTopologyJob.bind_payload,
    ),
    JobRegistration(
        name=TaskName.GDS_TOPOLOGY_COMPUTE.value,
        spec=ComputeGdsTopologyJob.spec,
        build=lambda: ComputeGdsTopologyJob(_container().gds_topology.compute()),
        bind_payload=ComputeGdsTopologyJob.bind_payload,
    ),
    JobRegistration(
        name=TaskName.RAG_PROFILE_GENERATE.value,
        spec=GenerateRAGProfileJob.spec,
        build=lambda: GenerateRAGProfileJob(_container().rag_profile.generate()),
    ),
    JobRegistration(
        name=TaskName.EMOTION_SUGGESTIONS_GENERATE.value,
        spec=GenerateEmotionSuggestionsJob.spec,
        build=lambda: GenerateEmotionSuggestionsJob(_container().emotion.generate()),
    ),
    JobRegistration(
        name=TaskName.FORGETTING_SCAN.value,
        spec=ScanBackgroundJob.spec,
        build=lambda: ScanBackgroundJob(_container().automatic_forgetting.scan),
        time_limit=600,
        soft_time_limit=540,
        bind_payload=ScanBackgroundJob.bind_payload,
    ),
    JobRegistration(
        name=TaskName.FORGETTING_RUN_FOR_USER.value,
        spec=RunAutomaticForgettingJob.spec,
        build=lambda: RunAutomaticForgettingJob(_container().automatic_forgetting),
        time_limit=1200,
        soft_time_limit=1080,
        bind_payload=RunAutomaticForgettingJob.bind_payload,
    ),
    JobRegistration(
        name=TaskName.FORGETTING_TRIGGER.value,
        spec=TriggerForgettingJob.spec,
        build=lambda: TriggerForgettingJob(_container().forgetting.trigger()),
    ),
    JobRegistration(
        name=TaskName.WORKING_MEMORY_DETAIL_GENERATE.value,
        spec=GenerateConversationDetailJob.spec,
        build=lambda: GenerateConversationDetailJob(_container().working_memory.generate()),
    ),
    JobRegistration(
        name=TaskName.PREDICTION_REPORT_PDF.value,
        spec=PredictionPdfJob.spec,
        build=lambda: PredictionPdfJob(get_runtime().files.upload_prediction_pdf),
    ),
    JobRegistration(
        name=TaskName.HEALTH_PING.value,
        spec=PingJob.spec,
        # The health job probes infrastructure by definition; the runtime is the
        # probe, and importing it here is the one deliberate exception.
        build=lambda: PingJob(get_runtime()),
    ),
    JobRegistration(
        name=TaskName.WORKSPACE_STATISTICS_SCAN.value,
        spec=ScanWorkspaceStatistics.spec,
        build=lambda: ScanWorkspaceStatistics(_container().workspace_statistics),
        bind_payload=ScanWorkspaceStatistics.bind_payload,
        time_limit=600, soft_time_limit=540, retry_policy=TaskRetryPolicy((), 0),
    ),
    JobRegistration(
        name=TaskName.WORKSPACE_STATISTICS_SNAPSHOT.value,
        spec=RefreshWorkspaceSnapshot.spec,
        build=lambda: RefreshWorkspaceSnapshot(_container().workspace_statistics),
        bind_payload=RefreshWorkspaceSnapshot.bind_payload,
        time_limit=3600, soft_time_limit=3300, retry_policy=TaskRetryPolicy((), 1),
        run_attempt=run_snapshot,
    ),
    JobRegistration(
        name=TaskName.USER_TAGS_SCAN.value,
        spec=ScanBackgroundJob.spec,
        build=lambda: ScanBackgroundJob(_container().user_tags.scan),
        time_limit=600,
        soft_time_limit=540,
        bind_payload=ScanBackgroundJob.bind_payload,
    ),
    JobRegistration(
        name=TaskName.USER_TAGS_REFRESH.value,
        spec=RefreshUserTagsJob.spec,
        build=lambda: RefreshUserTagsJob(_container().user_tags),
        time_limit=120,
        soft_time_limit=90,
        bind_payload=RefreshUserTagsJob.bind_payload,
    ),
    JobRegistration(
        name=TaskName.EXPIRED_END_USER_SCAN.value,
        spec=ScanBackgroundJob.spec,
        build=lambda: ScanBackgroundJob(_container().expired_end_user.scan),
        time_limit=600,
        soft_time_limit=540,
        bind_payload=ScanBackgroundJob.bind_payload,
    ),
    JobRegistration(
        name=TaskName.EXPIRED_END_USER_DELETE.value,
        spec=DeleteExpiredEndUserJob.spec,
        build=lambda: DeleteExpiredEndUserJob(_container().expired_end_user),
        bind_payload=DeleteExpiredEndUserJob.bind_payload,
    ),
    JobRegistration(
        name=TaskName.DRAFT_DATA_SCAN.value,
        spec=ScanBackgroundJob.spec,
        build=lambda: ScanBackgroundJob(_container().draft_data.scan),
        time_limit=600,
        soft_time_limit=540,
        bind_payload=ScanBackgroundJob.bind_payload,
        retry_policy=TaskRetryPolicy((), 0),
    ),
    JobRegistration(
        name=TaskName.DRAFT_DATA_CLEAN.value,
        spec=CleanDraftDataJob.spec,
        build=lambda: CleanDraftDataJob(_container().draft_data),
        bind_payload=CleanDraftDataJob.bind_payload,
        time_limit=3600,
        soft_time_limit=3000,
        retry_policy=TaskRetryPolicy((), 0),
    ),
    JobRegistration(
        name=TaskName.PROFILE_CACHE_GENERATE.value,
        spec=GenerateProfileCacheJob.spec,
        build=lambda: GenerateProfileCacheJob(_container().profile_cache.generate()),
    ),
    JobRegistration(
        name=TaskName.PROFILE_CACHE_GENERATE_WORKSPACE.value,
        spec=FanOutWorkspaceJob.spec,
        build=lambda: FanOutWorkspaceJob(_container().profile_cache.fan_out),
    ),
    JobRegistration(
        name=TaskName.PROFILE_CACHE_SCAN.value,
        spec=ScanProfileCachesJob.spec,
        build=lambda: ScanProfileCachesJob(_container().profile_cache.scan()),
    ),
    JobRegistration(
        name=TaskName.MEMORY_INCREMENT_WRITE_TOTAL.value,
        spec=WriteTotalMemoryJob.spec,
        build=lambda: WriteTotalMemoryJob(_container().write_total_memory),
        bind_payload=WriteTotalMemoryJob.bind_payload,
        time_limit=3600,
        soft_time_limit=3000,
        retry_policy=TaskRetryPolicy((), 0),
        run_attempt=_run_with_own_result,
    ),
    JobRegistration(
        name=TaskName.MEMORY_INCREMENT_WRITE_ALL_WORKSPACES.value,
        spec=WriteAllWorkspacesMemoryJob.spec,
        build=lambda: WriteAllWorkspacesMemoryJob(_container().memory_increment),
        bind_payload=WriteAllWorkspacesMemoryJob.bind_payload,
        time_limit=3600,
        soft_time_limit=3300,
        # The API declared three retries but never retried an append automatically.
        retry_policy=TaskRetryPolicy((), 3),
    ),
    JobRegistration(
        name=TaskName.METADATA_MIGRATION_SCAN.value,
        spec=ScanMetadataMigrationJob.spec,
        build=lambda: ScanMetadataMigrationJob(get_container().metadata_migration.scan()),
    ),
    JobRegistration(
        name=TaskName.METADATA_MIGRATION_DO.value,
        spec=DoMetadataMigrationJob.spec,
        build=lambda: DoMetadataMigrationJob(get_container().metadata_migration.do()),
    ),
    JobRegistration(
        name=TaskName.EMOTION_STATS_SCAN.value,
        spec=ScanEmotionStatsJob.spec,
        build=lambda: ScanEmotionStatsJob(_container().emotion_stats),
        bind_payload=ScanEmotionStatsJob.bind_payload,
        time_limit=300,
        soft_time_limit=270,
        retry_policy=TaskRetryPolicy((), 0),
    ),
    JobRegistration(
        name=TaskName.EMOTION_STATS_SYNC_FOR_USER.value,
        spec=SyncEmotionStatsForUserJob.spec,
        build=lambda: SyncEmotionStatsForUserJob(_container().emotion_stats),
        bind_payload=SyncEmotionStatsForUserJob.bind_payload,
        time_limit=300,
        soft_time_limit=270,
        retry_policy=TaskRetryPolicy((), 3),
        run_attempt=run_emotion_sync,
    ),
    JobRegistration(
        name=TaskName.AI_PERSONALITY_SCAN.value,
        spec=ScanPersonalityJob.spec,
        build=lambda: ScanPersonalityJob(_container().ai_personality),
        time_limit=600,
        soft_time_limit=540,
        bind_payload=ScanBackgroundJob.bind_payload,
        retry_policy=TaskRetryPolicy((), 0),
    ),
    JobRegistration(
        name=TaskName.AI_PERSONALITY_EXTRACT.value,
        spec=ExtractPersonalityJob.spec,
        build=lambda: ExtractPersonalityJob(_container().ai_personality),
        time_limit=180,
        soft_time_limit=150,
        bind_payload=ExtractPersonalityJob.bind_payload,
        retry_policy=TaskRetryPolicy((), 0),
        run_attempt=_run_with_own_result,
    ),
    JobRegistration(
        name=TaskName.IMPLICIT_EMOTIONS_SCAN.value,
        spec=ScanBackgroundJob.spec,
        build=lambda: ScanBackgroundJob(_container().implicit_emotions.scan),
        time_limit=300,
        soft_time_limit=270,
        bind_payload=ScanBackgroundJob.bind_payload,
    ),
    JobRegistration(
        name=TaskName.IMPLICIT_EMOTIONS_REFRESH.value,
        spec=RefreshImplicitEmotionsJob.spec,
        build=lambda: RefreshImplicitEmotionsJob(_container().implicit_emotions),
        time_limit=600,
        soft_time_limit=540,
        bind_payload=RefreshImplicitEmotionsJob.bind_payload,
    ),
    JobRegistration(
        name=TaskName.IMPLICIT_EMOTIONS_INIT_FOR_USERS.value,
        spec=InitializeImplicitEmotionsJob.spec,
        build=lambda: InitializeImplicitEmotionsJob(_container().implicit_emotions),
        time_limit=3600,
        soft_time_limit=3300,
        bind_payload=InitializeImplicitEmotionsJob.bind_payload,
    ),
    JobRegistration(
        name=TaskName.INTEREST_DISTRIBUTION_GENERATE.value,
        spec=GenerateInterestDistributionJob.spec,
        build=lambda: GenerateInterestDistributionJob(_container().interest.generate()),
    ),
    JobRegistration(
        name=TaskName.INTEREST_DISTRIBUTION_INIT_FOR_USERS.value,
        spec=PrewarmInterestDistributionsJob.spec,
        build=lambda: PrewarmInterestDistributionsJob(_container().interest.prewarm),
    ),
    JobRegistration(
        name=TaskName.ADMISSION_DISPATCH.value,
        spec=DispatchAdmissionJob.spec,
        build=lambda: DispatchAdmissionJob(_container().admission.dispatch()),
    ),
    JobRegistration(
        name=TaskName.ADMISSION_RECOVER.value,
        spec=RecoverAdmissionsJob.spec,
        build=lambda: RecoverAdmissionsJob(_container().admission.recover()),
    ),
    JobRegistration(
        name=TaskName.OUTBOX_PROJECTION.value,
        spec=OutboxProjectionJob.spec,
        build=lambda: OutboxProjectionJob(_container().outbox.projection()),
    ),
    JobRegistration(
        name=TaskName.OUTBOX_CLEANUP.value,
        spec=OutboxCleanupJob.spec,
        build=lambda: OutboxCleanupJob(_container().outbox.cleanup()),
        # The run stops on its own wall-clock budget; these limits derive from
        # the same constant so a raised budget cannot outlive the task. Both
        # stay under the global task limit the broker's visibility timeout uses.
        time_limit=int(MAX_CLEANUP_SECONDS) + 2 * CLEANUP_TIME_MARGIN_SECONDS,
        soft_time_limit=int(MAX_CLEANUP_SECONDS) + CLEANUP_TIME_MARGIN_SECONDS,
    ),
    JobRegistration(
        name=TaskName.WRITE_FAST.value,
        spec=FastWriteJob.spec,
        build=lambda: FastWriteJob(
            _container().fast_write.run(),
            resolve_target=_container().fast_write.resolve_target(),
        ),
    ),
    JobRegistration(
        name=TaskName.WRITE_GRAPH.value,
        spec=WriteGraphJob.spec,
        build=lambda: WriteGraphJob(
            _container().graph_write.execute(),
            resolve_target=_container().graph_write.resolve_target(),
        ),
    ),
    JobRegistration(
        name=TaskName.WRITE_RAG.value,
        spec=RagWriteJob.spec,
        build=lambda: RagWriteJob(_container().rag_write.write()),
        # API parity: ``process_rag_memory`` retried transient processing
        # failures. The idempotent ES upsert makes a replay safe. Payload and
        # config rejections are deterministic and must not spend a retry.
        retry_policy=TaskRetryPolicy(
            (Exception,),
            3,
            backoff=True,
            dont_autoretry_for=(RagWriteRejected, MemoryConfigRejected),
        ),
    ),
    JobRegistration(
        name=TaskName.FLUSH_CONVERSATION.value,
        spec=FlushConversationJob.spec,
        build=lambda: FlushConversationJob(_container().flush.flush_conversation()),
    ),
    JobRegistration(
        name=TaskName.SCENE_COMMUNITY_INCREMENTAL.value,
        spec=RunSceneCommunityIncrementalJob.spec,
        build=lambda: RunSceneCommunityIncrementalJob(
            _container().scene_community.incremental()
        ),
    ),
    JobRegistration(
        name=TaskName.SCENE_COMMUNITY_SCAN_PENDING.value,
        spec=ScanSceneCommunityPendingJob.spec,
        build=lambda: ScanSceneCommunityPendingJob(_container().scene_community.scan()),
    ),
    JobRegistration(
        name=TaskName.REEMBED_SCAN.value,
        spec=ScanReembedJobsJob.spec,
        build=lambda: ScanReembedJobsJob(_container().reembed.reconcile()),
        bind_payload=ScanReembedJobsJob.bind_payload,
        time_limit=300,
        soft_time_limit=270,
        retry_policy=TaskRetryPolicy((), 0),
    ),
    JobRegistration(
        name=TaskName.REEMBED_RUN_JOB.value,
        spec=RunReembedJobJob.spec,
        build=lambda: RunReembedJobJob(_container().reembed.run_job()),
        bind_payload=RunReembedJobJob.bind_payload,
        time_limit=3600,
        soft_time_limit=3300,
        retry_policy=TaskRetryPolicy((), 0),
    ),
    JobRegistration(
        name=TaskName.REEMBED_END_USER.value,
        spec=ProcessReembedEndUserJob.spec,
        build=lambda: ProcessReembedEndUserJob(_container().reembed.process_end_user()),
        bind_payload=ProcessReembedEndUserJob.bind_payload,
        time_limit=3600,
        soft_time_limit=3300,
        retry_policy=TaskRetryPolicy((), 0),
    ),
)


def get_jobs() -> tuple[JobRegistration, ...]:
    """The open-build jobs followed by every configured extension job."""

    return JOBS + tuple(
        JobRegistration(name=job.name, spec=job.spec, build=job.build)
        for job in extension_jobs(load_extensions())
    )
