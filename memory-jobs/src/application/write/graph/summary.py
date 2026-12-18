"""Chunk-level episodic summaries for one graph-write unit.

Ported from the API's ``memory_summary_generation``: one chat call per chunk
produces title, type and summary together, the summary is embedded, and the
result becomes a ``MemorySummary`` node derived from that chunk. Retries and
node fields match the API (2 attempts, 0.5s linear backoff, naive-UTC
created_at stamped when the node is built, ``metadata={"ref_id": ...}``).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.application.ports.shared.chat_model import ChatModel
from src.domain.shared.clock import utc_now_naive
from src.domain.shared.language import validate_language
from src.domain.write.graph.models import MemorySummaryNode

logger = logging.getLogger(__name__)

_SUMMARY_SYSTEM_PROMPT = "You are an expert memory summarizer."
SUMMARY_MAX_WORDS = 200

_VALID_EPISODIC_TYPES = frozenset(
    {"conversation", "project_work", "learning", "decision", "important_event"}
)
_EPISODIC_TYPE_MAPPING = {
    "对话": "conversation",
    "项目": "project_work",
    "工作": "project_work",
    "项目/工作": "project_work",
    "学习": "learning",
    "决策": "decision",
    "重要事件": "important_event",
    "事件": "important_event",
}

#: API parity: ``_SUMMARY_MAX_RETRIES = 2`` (two attempts total).
MAX_ATTEMPTS = 2


class EpisodicCombinedResponse(BaseModel):
    """Combined response: title + type + summary in one LLM call.

    Used by neo4j_memory_summary.jinja2 prompt to reduce per-chunk LLM calls from 2 to 1.
    """

    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    title: str = Field(
        ...,
        description="Concise title capturing the core subject or event.",
        min_length=1,
        max_length=200,
    )
    type: str = Field(
        ...,
        description=(
            "Episodic memory type classification "
            "(conversation/project_work/learning/decision/important_event)."
        ),
    )
    summary: str = Field(
        ...,
        description="Faithful summary of the input chunk.",
        min_length=1,
        max_length=5000,
    )

    @model_validator(mode="before")
    @classmethod
    def handle_list_input(cls, data: Any) -> Any:
        if isinstance(data, list):
            if len(data) == 0:
                raise ValueError("Received empty list from LLM")
            data = data[0]
        if not isinstance(data, dict):
            raise ValueError(f"Expected dict or list, got {type(data).__name__}")
        return data


@dataclass(frozen=True, slots=True)
class LlmMemorySummaryGenerator:
    """Summarise one chunk with the chat model and its embedding model."""

    model: ChatModel
    prompts: Any
    embed: Callable[[str], list[float]]
    max_words: int = SUMMARY_MAX_WORDS
    max_attempts: int = MAX_ATTEMPTS
    sleep: Callable[[float], None] = time.sleep

    def summarize(
        self,
        *,
        dialogue_id: str,
        chunk_id: str,
        content: str,
        end_user_id: str,
        run_id: str,
        config_id: str,
        language: str = "zh",
        ref_id: str = "",
    ) -> MemorySummaryNode | None:
        if not content or not content.strip():
            return None
        language = validate_language(language)
        for attempt in range(1, self.max_attempts + 1):
            try:
                prompt = self.prompts.memory_summary(
                    chunk_texts=content, max_words=self.max_words, language=language
                )
                structured = self.model.call_structured(
                    [
                        {"role": "system", "content": _SUMMARY_SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    EpisodicCombinedResponse,
                )
                summary_text = structured.summary.strip()
                if not summary_text:
                    return None
                episodic_type = structured.type.lower().strip()
                if episodic_type not in _VALID_EPISODIC_TYPES:
                    episodic_type = _EPISODIC_TYPE_MAPPING.get(
                        episodic_type, "conversation"
                    )
                embedding = self.embed(summary_text)
                return MemorySummaryNode(
                    id=uuid4().hex,
                    name=structured.title or f"MemorySummaryChunk_{chunk_id}",
                    end_user_id=end_user_id,
                    run_id=run_id,
                    created_at=utc_now_naive(),
                    dialog_id=dialogue_id,
                    chunk_ids=[chunk_id],
                    content=summary_text,
                    memory_type=episodic_type,
                    summary_embedding=embedding,
                    metadata={"ref_id": ref_id},
                    config_id=config_id or None,
                )
            except Exception as exc:  # noqa: BLE001 - summary is best effort
                if attempt == self.max_attempts:
                    logger.warning(
                        "chunk summary abandoned after %s attempts: chunk=%s dialogue=%s error=%s",
                        self.max_attempts,
                        chunk_id,
                        dialogue_id,
                        exc,
                        exc_info=True,
                    )
                    return None
                self.sleep(0.5 * attempt)
        return None


__all__ = [
    "EpisodicCombinedResponse",
    "LlmMemorySummaryGenerator",
    "MAX_ATTEMPTS",
    "SUMMARY_MAX_WORDS",
]