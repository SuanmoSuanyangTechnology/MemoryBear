"""Ceiling for source text sent to an embedding provider during a rebuild.

Same value and semantics as the API's ``app.core.embedding_text_limits`` and
this service's ``infrastructure.llm.embedding_text_limits``: the node keeps its
full text, only the vector input is capped.
"""

from __future__ import annotations

EMBEDDING_MAX_TEXT_CHARS = 5000


def truncate_for_embedding(text: str) -> str:
    if len(text) <= EMBEDDING_MAX_TEXT_CHARS:
        return text
    return text[:EMBEDDING_MAX_TEXT_CHARS]


__all__ = ["EMBEDDING_MAX_TEXT_CHARS", "truncate_for_embedding"]
