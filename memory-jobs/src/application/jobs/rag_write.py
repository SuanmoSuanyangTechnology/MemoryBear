"""Inbound job for one RAG memory unit.

Payload keys mirror the producer's per-message payload (memory-profile builds
them in ``MemoryWriteService._build_rag_payloads``). The handler keeps transport
concerns out of the use case; retry classification is expressed by the
exception types the use case raises.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from src.application.ports.jobs import JobHandler, JobSpec, ResourceClass
from src.application.write.rag.rag_job import (
    RagWriteResult,
    WriteRagMemoryPayloadUseCase,
)


class RagWriteJob(JobHandler):
    """Redirect, embed and upsert one RAG payload."""

    #: API parity: ``process_rag_memory`` retried transient failures. The ES
    #: upsert is idempotent (content-derived ``_id``), so a redelivery is safe;
    #: deterministic payload/config errors are excluded by the registration's
    #: retry policy.
    spec = JobSpec(resource_class=ResourceClass.LLM_BOUND, retryable=True)

    def __init__(self, use_case: WriteRagMemoryPayloadUseCase) -> None:
        self._use_case = use_case

    def handle(
        self, payload: Mapping[str, Any], *, attempt_token: str
    ) -> RagWriteResult:
        del attempt_token
        return self._use_case.execute(payload)


__all__ = ["RagWriteJob"]