"""Chunk-level episodic summaries for one graph-write unit.

Ported from the API's ``memory_summary_generation``: one chat call per chunk
produces title, type and summary together, the summary is embedded, and the
result becomes a ``MemorySummary`` node derived from that chunk.

The API treats a failing summary as a skipped node, not a failed write — it
retries a few times and then returns ``None``. This port keeps that contract:
the graph is already committed by the time a summary is attempted, so raising
here would turn a readable memory into a failed unit.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from src.application.ports.shared.chat_model import ChatModel
from src.application.ports.write.graph import GraphExtractionPrompts
from src.domain.write.graph.models import MemorySummaryNode

logger = logging.getLogger(__name__)

_SUMMARY_SYSTEM_PROMPT = "You are an expert memory summarizer."

#: API parity: the summary prompt asks for at most this many words.
SUMMARY_MAX_WORDS = 200

#: The vocabulary the summary type must end up in; anything else degrades to
#: ``conversation`` rather than storing a label no reader filters on.
_VALID_EPISODIC_TYPES = frozenset(
    {"conversation", "project_work", "learning", "decision", "important_event"}
)

#: Model-returned labels, including the Chinese ones the prompt sometimes yields.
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

#: API parity: ``_SUMMARY_MAX_RETRIES`` in the extraction engine.
MAX_ATTEMPTS = 3


class EpisodicSummaryResponse(BaseModel):
    """Title, type and summary in one call, as the prompt asks for them."""

    model_config = ConfigDict(extra="ignore")

    title: str = ""
    type: str = ""
    summary: str = Field(default="", description="The summarised chunk")


@dataclass(frozen=True, slots=True)
class LlmMemorySummaryGenerator:
    """Summarise one chunk with the chat model and its embedding model."""

    model: ChatModel
    prompts: GraphExtractionPrompts
    embed: Callable[[str], list[float]]
    max_words: int = SUMMARY_MAX_WORDS
    max_attempts: int = MAX_ATTEMPTS

    def summarize(
        self,
        *,
        dialogue_id: str,
        chunk_id: str,
        content: str,
        end_user_id: str,
        run_id: str,
        created_at: datetime,
        config_id: str,
        language: str,
    ) -> MemorySummaryNode | None:
        """Return the summary node, or ``None`` when this chunk yields none."""

        if not content.strip():
            return None

        prompt = self.prompts.memory_summary(
            chunk_texts=content, max_words=self.max_words, language=language
        )
        for attempt in range(1, self.max_attempts + 1):
            try:
                parsed = self.model.call_structured(
                    [
                        {"role": "system", "content": _SUMMARY_SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    EpisodicSummaryResponse,
                )
                summary_text = (getattr(parsed, "summary", "") or "").strip()
                if not summary_text:
                    return None
                return MemorySummaryNode(
                    id=uuid4().hex,
                    name=(
                        (getattr(parsed, "title", "") or "").strip()
                        or f"MemorySummaryChunk_{chunk_id}"
                    ),
                    end_user_id=end_user_id,
                    run_id=run_id,
                    created_at=created_at,
                    dialog_id=dialogue_id,
                    chunk_ids=[chunk_id],
                    content=summary_text,
                    memory_type=_normalise_type(getattr(parsed, "type", "")),
                    summary_embedding=self.embed(summary_text),
                    config_id=config_id or None,
                )
            except Exception as exc:  # noqa: BLE001 - a summary is best effort
                if attempt == self.max_attempts:
                    logger.warning(
                        "chunk summary abandoned after %s attempts: "
                        "chunk=%s dialogue=%s error=%s",
                        self.max_attempts,
                        chunk_id,
                        dialogue_id,
                        exc,
                    )
                    return None
                logger.debug(
                    "chunk summary attempt %s failed: chunk=%s error=%s",
                    attempt,
                    chunk_id,
                    exc,
                )
        return None


def _normalise_type(value: Any) -> str:
    """Map the model's label onto the stored vocabulary."""

    candidate = str(value or "").strip().lower()
    if candidate in _VALID_EPISODIC_TYPES:
        return candidate
    return _EPISODIC_TYPE_MAPPING.get(candidate, "conversation")


__all__ = [
    "EpisodicSummaryResponse",
    "LlmMemorySummaryGenerator",
    "SUMMARY_MAX_WORDS",
]
