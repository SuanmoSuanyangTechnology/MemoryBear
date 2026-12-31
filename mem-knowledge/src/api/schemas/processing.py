"""仅用于管理端文档跟踪的只读响应。"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

StageStatus = Literal[
    "pending",
    "running",
    "retry_wait",
    "succeeded",
    "failed",
    "partial_failed",
    "cancelled",
    "skipped",
    "disabled",
    "not_run",
    "unrecorded",
]
DocumentStatus = Literal["pending", "processing", "finalizing", "completed", "failed", "cancelled"]
TraceStatus = Literal["available", "syncing", "partial", "unavailable", "disabled", "unrecorded"]
PostprocessStates = dict[Literal["wiki", "faq", "graph"], StageStatus]


class ProcessingState(BaseModel):
    run_id: UUID
    run_seq: int
    revision: int
    document_status: DocumentStatus
    current_stage: str | None
    status_detail: str | None
    postprocess_status: StageStatus
    postprocess_states: PostprocessStates = Field(default_factory=dict)


class ProcessingStage(BaseModel):
    code: str
    status: StageStatus
    started_at: str | None = None
    ended_at: str | None = None
    duration_ms: int | None = None
    attempt_count: int = 0
    error_code: str | None = None
    message: str | None = None
    children: list["ProcessingStage"] = Field(default_factory=list)


class ProcessingObservation(BaseModel):
    name: str
    model: str | None = None
    stage: str | None = None
    attempt: int | None = None
    duration_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    failed: bool = False


class WikiPageTrace(BaseModel):
    """本轮文档的页面任务，计时包含排队和重试等待。"""

    page_id: UUID
    title: str
    status: StageStatus
    started_at: str | None = None
    ended_at: str | None = None
    duration_ms: int | None = None


class FAQBatchTrace(WikiPageTrace):
    """同一首发快照的一次生成任务，问题共享批次计时。"""

    job_id: UUID
    questions: list[str] = Field(default_factory=list)


class PostprocessDetails(BaseModel):
    wiki_pages: list[WikiPageTrace] = Field(default_factory=list)
    faq_batches: list[FAQBatchTrace] = Field(default_factory=list)


class DocumentTrace(BaseModel):
    run_id: UUID | None = None
    run_seq: int | None = None
    revision: int | None = None
    task_status: str | None = None
    document_status: DocumentStatus | None = None
    current_stage: str | None = None
    status_detail: str | None = None
    postprocess_status: StageStatus = "unrecorded"
    postprocess_states: PostprocessStates = Field(default_factory=dict)
    trace_status: TraceStatus = "unrecorded"
    server_time: str
    queued_at: str | None = None
    started_at: str | None = None
    ingest_finished_at: str | None = None
    queue_duration_ms: int | None = None
    ingest_duration_ms: int | None = None
    total_duration_ms: int | None = None
    error_code: str | None = None
    stages: list[ProcessingStage]
    postprocess_details: PostprocessDetails = Field(default_factory=PostprocessDetails)
    observations: list[ProcessingObservation] = Field(default_factory=list)
