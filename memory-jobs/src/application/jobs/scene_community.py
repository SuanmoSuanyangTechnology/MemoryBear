"""Inbound jobs use the same execution policies as generation and scan jobs."""

from collections.abc import Mapping
from typing import Any

from src.application.jobs.payload import required_text
from src.application.ports.jobs import JobHandler, JobSpec, ResourceClass
from src.application.scene_community.dto import SceneCommunityResult, SceneCommunityScanReport
from src.application.scene_community.run import RunSceneCommunityIncrementalUseCase
from src.application.scene_community.scan import ScanSceneCommunityPendingUseCase
from src.domain.shared.ids import parse_uuid


class RunSceneCommunityIncrementalJob(JobHandler):
    spec = JobSpec(resource_class=ResourceClass.LLM_BOUND)

    def __init__(self, use_case: RunSceneCommunityIncrementalUseCase) -> None:
        self._use_case = use_case

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> SceneCommunityResult:
        end_user_id = required_text(payload, "end_user_id")
        if parse_uuid(end_user_id) is None:
            raise ValueError(f"invalid end_user_id: {end_user_id!r}")
        trigger = payload.get("trigger", "threshold")
        if trigger not in ("threshold", "scheduled"):
            raise ValueError("invalid SceneCommunity trigger")
        return self._use_case.execute(end_user_id, trigger=trigger)


class ScanSceneCommunityPendingJob(JobHandler):
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=False)

    def __init__(self, use_case: ScanSceneCommunityPendingUseCase) -> None:
        self._use_case = use_case

    def handle(
        self, _payload: Mapping[str, Any], *, attempt_token: str
    ) -> SceneCommunityScanReport:
        return self._use_case.execute()
