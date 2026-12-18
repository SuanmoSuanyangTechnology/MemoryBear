"""Extraction-failure alert vocabulary.

The write counterpart of ``MemoryExtractionBusinessError``: a stable, renderable
description of *what* broke, carrying no message, no SQL, no prompt and no model
output. Only these four fields travel to the notification center, which is why
they are validated here rather than at the HTTP boundary — an unsupported value
would make the worker discard the obligation as ``skipped_terminal``.

The allow-lists mirror ``mem_kernel.core.memory.exceptions`` exactly. Change
both sides together.
"""

from __future__ import annotations

from dataclasses import dataclass

EXTRACTION_ALERT_CODES: frozenset[str] = frozenset(
    {"MODEL_CALL_FAILED", "STRUCTURED_RESULT_PARSE_FAILED"}
)
EXTRACTION_ALERT_STAGES: frozenset[str] = frozenset(
    {"model_call", "structured_result_parse"}
)
EXTRACTION_ALERT_IMPACTS: frozenset[str] = frozenset(
    {"memory_not_reliably_formed", "memory_vector_incomplete"}
)
EXTRACTION_ALERT_MODEL_TYPES: frozenset[str] = frozenset(
    {"llm", "embedding", "rerank"}
)

#: API parity: the longest ``model_name`` the notification center renders.
MAX_MODEL_NAME_LENGTH = 255


@dataclass(frozen=True, slots=True)
class ExtractionAlert:
    """What broke, in the notification center's vocabulary."""

    code: str
    stage: str
    impact: str
    model_type: str
    #: The exception type only — never its text, which can carry user content.
    detail: str = ""

    @classmethod
    def create(
        cls,
        *,
        code: str,
        stage: str,
        impact: str,
        model_type: str,
        detail: str = "",
    ) -> ExtractionAlert:
        if code not in EXTRACTION_ALERT_CODES:
            raise ValueError(f"unsupported extraction alert code: {code!r}")
        if stage not in EXTRACTION_ALERT_STAGES:
            raise ValueError(f"unsupported extraction alert stage: {stage!r}")
        if impact not in EXTRACTION_ALERT_IMPACTS:
            raise ValueError(f"unsupported extraction alert impact: {impact!r}")
        if model_type not in EXTRACTION_ALERT_MODEL_TYPES:
            raise ValueError(f"unsupported extraction alert model type: {model_type!r}")
        return cls(code=code, stage=stage, impact=impact, model_type=model_type, detail=detail)

    @classmethod
    def model_call_failed(
        cls, detail: str = "", *, model_type: str = "llm"
    ) -> ExtractionAlert:
        """API parity: ``MemoryExtractionBusinessError.model_call_failed``."""

        return cls.create(
            code="MODEL_CALL_FAILED",
            stage="model_call",
            impact="memory_not_reliably_formed",
            model_type=model_type,
            detail=detail,
        )

    @classmethod
    def structured_result_parse_failed(cls, detail: str = "") -> ExtractionAlert:
        """API parity: ``MemoryExtractionBusinessError.structured_result_parse_failed``."""

        return cls.create(
            code="STRUCTURED_RESULT_PARSE_FAILED",
            stage="structured_result_parse",
            impact="memory_not_reliably_formed",
            model_type="llm",
            detail=detail,
        )

    @classmethod
    def embedding_generation_failed(cls, detail: str = "") -> ExtractionAlert:
        """API parity: ``MemoryExtractionBusinessError.embedding_generation_failed``."""

        return cls.create(
            code="MODEL_CALL_FAILED",
            stage="model_call",
            impact="memory_vector_incomplete",
            model_type="embedding",
            detail=detail,
        )


__all__ = [
    "EXTRACTION_ALERT_CODES",
    "EXTRACTION_ALERT_IMPACTS",
    "EXTRACTION_ALERT_MODEL_TYPES",
    "EXTRACTION_ALERT_STAGES",
    "MAX_MODEL_NAME_LENGTH",
    "ExtractionAlert",
]
