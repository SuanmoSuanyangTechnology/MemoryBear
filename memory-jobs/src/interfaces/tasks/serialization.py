"""The wire shape of every job result.

Application handlers return their own result objects; this module is the only
place that turns one into the JSON a caller reads. Keeping it here means a use
case does not decide what a caller sees, and another executor adapter reuses the
same shapes.

The key names below are a cross-service contract, not an implementation detail:

* ``memory-profile`` reads ``items``/``cacheable`` from the interest result,
  ``status``/``end_user_id``/``insight_success``/``summary_success``/``errors``
  from a profile-cache unit, and ``total_users``/``successful``/``failed``/
  ``errors`` from the workspace fan-out;
* the scan and pre-warm payloads are operational reports nobody parses, but
  ``status`` and the counters have always been there.

The executor adapter supplies the attempt's ``task_id`` after serialization
when the result does not already provide one.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from src.application.dto import (
    FanOutReport,
    MetadataMigrationResult,
    MetadataMigrationScanReport,
    ScanReport,
)
from src.application.emotion.dto import EmotionSuggestionsResult
from src.application.flush_conversation import FlushSweepReport
from src.application.forgetting.dto import ForgettingResult
from src.application.gds_topology import GdsTopologyResult, GdsTopologyScanReport
from src.application.interest.generate import InterestDistributionResult
from src.application.jobs.health_ping import HealthReport
from src.application.jobs.interest_prewarm import PrewarmJobResult
from src.application.jobs.prediction_report import PdfResult
from src.application.ports.admission.admission import DispatchReport, RecoverReport
from src.application.ports.outbox.outbox import CleanupReport, ProjectionReport
from src.application.ports.reembed import ReembedTaskResult
from src.application.ports.write.graph import WriteGraphResult
from src.application.profile_cache.generate import ProfileCacheResult
from src.application.rag_profile.dto import RAGProfileResult
from src.application.scene_community.dto import SceneCommunityResult, SceneCommunityScanReport
from src.application.scene_summary.dto import SceneSummaryResult, SceneSummaryScanReport
from src.application.shared.background import BackgroundDispatchReport, BackgroundWorkResult
from src.application.working_memory.dto import ConversationDetailResult
from src.application.workspace_statistics import SnapshotDispatchReport
from src.application.write.fast.fast_write import FastWriteResult
from src.application.write.rag.rag_job import RagWriteResult
from src.extensions import extension_serializers, load_extensions


def _gds_topology_scan(report: GdsTopologyScanReport) -> dict[str, Any]:
    return {
        "status": "SUCCESS",
        "dispatched": report.dispatched,
        "dispatched_user_ids": report.dispatched_user_ids,
        "skip_inflight": report.skip_inflight,
    }


def _gds_topology(result: GdsTopologyResult) -> dict[str, Any]:
    return dict(result.values)


def _rag_profile(result: RAGProfileResult) -> dict[str, Any]:
    return {"data": result.data}


def _emotion_suggestions(result: EmotionSuggestionsResult) -> dict[str, Any]:
    return {"data": result.data}


def _forgetting(result: ForgettingResult) -> dict[str, Any]:
    return {"data": result.data}


def _conversation_detail(result: ConversationDetailResult) -> dict[str, Any]:
    return {"data": result.data}


def _health(report: HealthReport) -> dict[str, Any]:
    return {"dependencies": report.dependencies}


def _scan(report: ScanReport) -> dict[str, Any]:
    return {
        "status": "SUCCESS",
        "dispatched": report.dispatched,
        "skip_no_change": report.skip_no_change,
        "skip_fresh": report.skip_fresh,
        "skip_inflight": report.skip_inflight,
        "failed": report.failed,
        "page_failures": report.page_failures,
        "elapsed_seconds": report.elapsed_seconds,
    }


def _fan_out(report: FanOutReport) -> dict[str, Any]:
    return {
        "total_users": report.total_users,
        "successful": report.successful,
        "failed": report.failed,
        "errors": report.errors,
    }


def _profile_cache(result: ProfileCacheResult) -> dict[str, Any]:
    if result.skipped_reason is not None:
        return {
            "status": "skipped",
            "reason": result.skipped_reason,
            "end_user_id": result.end_user_id,
            "workspace_id": result.workspace_id,
        }
    return {
        "end_user_id": result.end_user_id,
        "insight_success": result.insight_success,
        "summary_success": result.summary_success,
        "errors": result.errors,
    }


def _interest(result: InterestDistributionResult) -> dict[str, Any]:
    return {"items": result.items, "cacheable": result.cacheable}


def _prewarm(result: PrewarmJobResult) -> dict[str, Any]:
    report = result.report
    return {
        "status": "SUCCESS",
        "dispatched": report.dispatched,
        "skipped_cached": report.skipped_cached,
        "skipped_missing": report.skipped_missing,
        "invalid": result.invalid,
        "failed": report.failed,
        "errors": report.errors,
        "elapsed_seconds": result.elapsed_seconds,
    }


def _metadata_migration_scan(report: MetadataMigrationScanReport) -> dict[str, Any]:
    return {
        "status": "SUCCESS",
        "dispatched": report.dispatched,
        "skipped_inflight": report.skipped_inflight,
        "skipped_circuit_breaker": report.skipped_circuit_breaker,
        "failed": report.failed,
        "page_failures": report.page_failures,
        "elapsed_seconds": report.elapsed_seconds,
    }


def _metadata_migration(result: MetadataMigrationResult) -> dict[str, Any]:
    return {
        "status": result.status,
        "end_user_id": result.end_user_id,
        "workspace_id": result.workspace_id,
        "reason": result.reason,
        "operations_applied": result.operations_applied,
        "operations_rejected": result.operations_rejected,
    }


def _admission_dispatch(report: DispatchReport) -> dict[str, Any]:
    return {
        "status": report.status,
        "unit_key": report.unit_key,
        "task_id": report.task_id,
        "reason": report.reason,
    }


def _admission_recover(report: RecoverReport) -> dict[str, Any]:
    return {
        "status": report.status,
        "expired": report.expired,
        "finalized": report.finalized,
        "scanned_units": report.scanned_units,
        "woke": report.woke,
        "errors": report.errors,
    }


def _outbox_projection(report: ProjectionReport) -> dict[str, Any]:
    # Same counters the API's ``scan_outbox_projection`` returns; operational,
    # no caller parses them.
    return {
        "claimed": report.claimed,
        "processed": report.processed,
        "failed": report.failed,
        "lost": report.lost,
        "expired": report.expired,
    }


def _outbox_cleanup(report: CleanupReport) -> dict[str, Any]:
    # Same counters the API's ``cleanup_outbox`` returns.
    return {
        "processed": report.processed,
        "failed": report.failed,
    }


def _flush_sweep(report: FlushSweepReport) -> dict[str, Any]:
    return {
        "status": "SUCCESS",
        "candidates": report.candidates,
        "conversations": report.conversations,
        "dispatched": report.dispatched,
        "skipped_active": report.skipped_active,
        "skipped_non_user": report.skipped_non_user,
        "check_failed": report.check_failed,
        "abandoned": report.abandoned,
        "rejected": report.rejected,
        "failed": report.failed,
        "elapsed_seconds": round(float(report.elapsed_seconds), 3),
    }


def _scene_community(result: SceneCommunityResult) -> dict[str, Any]:
    return dict(result.data)


def _scene_community_scan(report: SceneCommunityScanReport) -> dict[str, Any]:
    return {
        "pages": report.pages,
        "candidates": report.candidates,
        "skipped": report.skipped,
        "dispatched": report.dispatched,
        "dispatch_failed": report.dispatch_failed,
        "skipped_due_to_lock": report.skipped_due_to_lock,
    }


def _scene_summary(result: SceneSummaryResult) -> dict[str, Any]:
    return dict(result.values)


def _scene_summary_scan(report: SceneSummaryScanReport) -> dict[str, Any]:
    return dict(report.values)


def _background_dispatch(report: BackgroundDispatchReport) -> dict[str, Any]:
    return {
        "status": "PARTIAL_FAILURE" if report.failed else "SUCCESS",
        "candidates": report.candidates,
        "dispatched": report.dispatched,
        "skip_inflight": report.skip_inflight,
        "failed": report.failed,
    }


def _background_work(result: BackgroundWorkResult) -> dict[str, Any]:
    return {"status": result.status, **result.details}


def _write_graph(result: WriteGraphResult) -> dict[str, Any]:
    """The graph write's counters, plus the degradation a caller may surface.

    Mirrors the API's task result shape (``status`` / ``extraction``) with the
    same field names the profile side already reads from a fast write.
    """

    return {
        "status": result.status,
        "dialogue_id": result.dialogue_id,
        "statement_count": result.statement_count,
        "entity_count": result.entity_count,
        "relationship_count": result.relationship_count,
        "degraded_error": result.degraded_error,
        **dict(result.detail),
    }


def _reembed_result(result: ReembedTaskResult) -> dict[str, Any]:
    return dict(result.values)


_SERIALIZERS: dict[type, Callable[[Any], dict[str, Any]]] = {
    ReembedTaskResult: _reembed_result,
    SnapshotDispatchReport: asdict,
    BackgroundDispatchReport: _background_dispatch,
    BackgroundWorkResult: _background_work,
    GdsTopologyScanReport: _gds_topology_scan,
    GdsTopologyResult: _gds_topology,
    RAGProfileResult: _rag_profile,
    EmotionSuggestionsResult: _emotion_suggestions,
    ForgettingResult: _forgetting,
    ConversationDetailResult: _conversation_detail,
    FastWriteResult: lambda result: result.as_dict(),
    RagWriteResult: lambda result: result.as_dict(),
    WriteGraphResult: _write_graph,
    HealthReport: _health,
    PdfResult: asdict,
    ScanReport: _scan,
    FanOutReport: _fan_out,
    ProfileCacheResult: _profile_cache,
    InterestDistributionResult: _interest,
    PrewarmJobResult: _prewarm,
    MetadataMigrationScanReport: _metadata_migration_scan,
    MetadataMigrationResult: _metadata_migration,
    DispatchReport: _admission_dispatch,
    RecoverReport: _admission_recover,
    ProjectionReport: _outbox_projection,
    CleanupReport: _outbox_cleanup,
    FlushSweepReport: _flush_sweep,
    SceneSummaryResult: _scene_summary,
    SceneSummaryScanReport: _scene_summary_scan,
    SceneCommunityResult: _scene_community,
    SceneCommunityScanReport: _scene_community_scan,
    **extension_serializers(load_extensions()),
}


def serialize(result: object) -> dict[str, Any]:
    """Render one job result; an unknown type is a wiring bug, not a payload."""

    serializer = _SERIALIZERS.get(type(result))
    if serializer is None:
        raise TypeError(
            f"no serializer for job result {type(result).__name__}; "
            "add it to src/interfaces/tasks/serialization.py"
        )
    return serializer(result)
