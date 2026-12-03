"""Embedding-model port.

The method names are langchain's ``Embeddings`` vocabulary, so the packaged
remote adapter and any test double satisfy this protocol structurally and no
per-consumer adapter is needed.
"""

from __future__ import annotations

from typing import Protocol


class EmbeddingModel(Protocol):
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


__all__ = ["EmbeddingModel"]
