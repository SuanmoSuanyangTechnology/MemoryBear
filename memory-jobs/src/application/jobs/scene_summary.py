"""Task payload binding and resource policy for the summary chain."""

from collections.abc import Mapping
from typing import Any

from src.application.ports.jobs import JobHandler, JobSpec, ResourceClass
from src.application.scene_summary.dto import SceneSummaryResult, SceneSummaryScanReport
from src.application.scene_summary.generate import GenerateSceneSummaryUseCase
from src.application.scene_summary.scan import ScanSceneSummaryIdleUseCase
from src.application.scene_summary.schemas import GenerateSceneSummaryPayload


class GenerateSceneSummaryJob(JobHandler):
    spec = JobSpec(resource_class=ResourceClass.LLM_BOUND, retryable=True, acks_late=True)

    def __init__(self, use_case: GenerateSceneSummaryUseCase):
        self._use_case = use_case

    @staticmethod
    def bind_payload(
        end_user_id: str,
        config_id: str,
        scene_start_message_id: str,
        close_reason: str,
        close_before_message_id: str | None = None,
        idle_high_watermark_message_id: str | None = None,
    ) -> dict[str, Any]:
        return dict(
            end_user_id=end_user_id,
            config_id=config_id,
            scene_start_message_id=scene_start_message_id,
            close_reason=close_reason,
            close_before_message_id=close_before_message_id,
            idle_high_watermark_message_id=idle_high_watermark_message_id,
        )

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> SceneSummaryResult:
        return self._use_case.execute(GenerateSceneSummaryPayload(**self.bind_payload(**payload)))


class ScanSceneSummaryIdleJob(JobHandler):
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=True)

    def __init__(self, use_case: ScanSceneSummaryIdleUseCase):
        self._use_case = use_case

    @staticmethod
    def bind_payload(
        limit: int = 100, batch_size: int = 200, scan_budget: int = 2000
    ) -> dict[str, Any]:
        return dict(limit=limit, batch_size=batch_size, scan_budget=scan_budget)

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> SceneSummaryScanReport:
        return self._use_case.execute(**self.bind_payload(**payload))
