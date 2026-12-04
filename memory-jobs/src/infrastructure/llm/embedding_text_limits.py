"""Ceiling for document text sent to an embedding provider.

Dialogue and scene-community document vectors are built from at most
``EMBEDDING_MAX_TEXT_CHARS`` characters, while query vectors are left untouched.
The node keeps its full text: only the text handed to the provider is capped, so
a model switch never changes which text a node's vector represents.
"""

from __future__ import annotations

from src.application.ports.shared.embedding_model import EmbeddingModel

#: Longest text (in characters) sent to the embedding provider.
EMBEDDING_MAX_TEXT_CHARS = 5000


def truncate_for_embedding(text: str) -> str:
    """Return ``text`` capped at :data:`EMBEDDING_MAX_TEXT_CHARS` characters.

    ``len`` counts Unicode code points, so a CJK character costs one.
    """

    if len(text) <= EMBEDDING_MAX_TEXT_CHARS:
        return text
    return text[:EMBEDDING_MAX_TEXT_CHARS]


class LimitedEmbeddingModel:
    """Apply the API's document cap over a remote embedding model.

    Only ``embed_documents`` truncates. ``embed_query`` is a retrieval query and
    stays byte-for-byte, exactly like the API shell.
    """

    def __init__(self, inner: EmbeddingModel) -> None:
        self._inner = inner

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        return self._inner.embed_documents(
            [truncate_for_embedding(text) for text in texts]
        )

    def embed_query(self, text: str) -> list[float]:
        return self._inner.embed_query(text)


__all__ = [
    "EMBEDDING_MAX_TEXT_CHARS",
    "LimitedEmbeddingModel",
    "truncate_for_embedding",
]
