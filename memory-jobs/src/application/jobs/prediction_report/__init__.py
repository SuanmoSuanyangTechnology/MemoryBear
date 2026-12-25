"""Render a prediction report and return only its uploaded file identifier."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from time import time
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from src.application.jobs.prediction_report.pdf_renderer import render_pdf
from src.application.ports.jobs import JobSpec, ResourceClass


class PdfRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    run_id: UUID
    tenant_id: UUID
    workspace_id: UUID
    actor_id: UUID
    deadline: float
    title: str
    paragraphs: list[tuple[Literal["body", "heading", "statement", "meta", "note"], str]]


@dataclass(frozen=True, slots=True)
class PdfResult:
    file_id: str


class PredictionPdfJob:
    # Upload creates a new file on every call. Do not replay uncertain writes.
    spec = JobSpec(resource_class=ResourceClass.QUICK, acks_late=False)

    def __init__(self, upload: Callable[..., str]) -> None:
        self._upload = upload

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> PdfResult:
        request = PdfRequest.model_validate(payload)
        remaining = request.deadline - time()
        if remaining <= 0:
            raise TimeoutError("Prediction report expired before rendering")
        content = render_pdf(request.title, request.paragraphs, timeout=remaining)
        remaining = request.deadline - time()
        if remaining <= 0:
            raise TimeoutError("Prediction report expired before upload")
        file_id = self._upload(
            tenant_id=request.tenant_id,
            workspace_id=request.workspace_id,
            actor_id=request.actor_id,
            run_id=request.run_id,
            content=content,
            timeout=remaining,
        )
        return PdfResult(file_id)
