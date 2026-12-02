"""Inbound handlers for the GDS scan and per-user calculation."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from src.application.gds_topology import (
    ComputeGdsTopologyUseCase,
    GdsTopologyResult,
    GdsTopologyScanReport,
    ScanGdsTopologyUseCase,
)
from src.application.ports.jobs import JobHandler, JobSpec, ResourceClass


class ScanGdsTopologyJob(JobHandler):
    spec = JobSpec(resource_class=ResourceClass.DEFAULT, acks_late=False)

    def __init__(self, use_case: ScanGdsTopologyUseCase) -> None:
        self._use_case = use_case

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> GdsTopologyScanReport:
        return self._use_case.execute()


class ComputeGdsTopologyJob(JobHandler):
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=False)

    def __init__(self, use_case: ComputeGdsTopologyUseCase) -> None:
        self._use_case = use_case

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> GdsTopologyResult:
        return self._use_case.execute(
            end_user_id=payload["end_user_id"],
            inflight_token=payload.get("inflight_token"),
            task_id=attempt_token or None,
        )
