"""Embedding-model port.

The method names are langchain's ``Embeddings`` vocabulary, so the packaged
remote runtime (``RemoteRedBearEmbeddings``) satisfies this protocol
structurally and no per-consumer adapter is needed.

Consumers that require a stricter contract (a vector for every input, none
empty) validate at their own boundary — see ``EmbedGraphNodesUseCase``.
"""

from __future__ import annotations

from typing import Protocol


class EmbeddingModel(Protocol):
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


__all__ = ["EmbeddingModel"]