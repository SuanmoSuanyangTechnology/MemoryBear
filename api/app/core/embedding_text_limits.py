"""Shared ceiling for text sent to an embedding provider.

Both the write path and the re-embedding path cap their source text at the same
length so a model switch does not change which text a node's vector represents.
The cap applies to document/text embeddings; query embeddings are left as-is
(queries are short, and truncating them would change retrieval semantics).
"""

from __future__ import annotations

#: Longest text (in characters) sent to the embedding provider.
EMBEDDING_MAX_TEXT_CHARS = 5000


def truncate_for_embedding(text: str) -> str:
    """Return ``text`` capped at :data:`EMBEDDING_MAX_TEXT_CHARS` characters.

    ``len`` counts Unicode code points, so a CJK character costs one.
    """
    if len(text) <= EMBEDDING_MAX_TEXT_CHARS:
        return text
    return text[:EMBEDDING_MAX_TEXT_CHARS]


__all__ = ["EMBEDDING_MAX_TEXT_CHARS", "truncate_for_embedding"]