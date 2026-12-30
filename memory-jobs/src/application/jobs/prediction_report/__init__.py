"""Render a prediction report and return only its uploaded file identifier."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from time import time
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.application.jobs.prediction_report.pdf_renderer import render_pdf
from src.application.ports.jobs import JobSpec, ResourceClass


class PdfRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    run_id: UUID
    tenant_id: UUID
    workspace_id: UUID
    actor_id: UUID
    deadline: float = Field(gt=0, allow_inf_nan=False)
    title: str = Field(max_length=500)
    paragraphs: list[
        tuple[
            Literal["body", "heading", "statement", "meta", "note"],
            Annotated[str, Field(max_length=10_000)],
        ]
    ] = Field(max_length=500)

    @model_validator(mode="after")
    def check_report_size(self) -> Self:
        if len(self.title) + sum(len(text) for _, text in self.paragraphs) > 100_000:
            raise ValueError("Prediction report exceeds 100000 characters")
        return self


@dataclass(frozen=True, slots=True)
class PdfResult:
    file_id: str


class PredictionPdfJob:
    # Upload creates a new file on every call. Do not replay uncertain writes.
    spec = JobSpec(resource_class=ResourceClass.QUICK, acks_late=False)

    def __init__(self, upload: Callable[..., str]) -> None:
        self._upload = upload

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> PdfResult:
        del attempt_token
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
