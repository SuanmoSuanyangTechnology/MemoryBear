"""Ports of the RAG Elasticsearch write step.

The RAG path is independent of the graph: one message becomes one ES document
whose ``_id`` is the uuid5 derived at dispatch time, so a replay overwrites the
same row. The store port only needs an idempotent upsert; index naming and
document normalisation come from the shared ``memory-storage-schema`` package.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol


class RagWriteError(RuntimeError):
    """The ES document could not be written."""


class RagMemoryStore(Protocol):
    """Idempotent upsert of one RAG memory document."""

    def upsert(self, *, index: str, document: Mapping[str, object]) -> None: ...


__all__ = ["RagMemoryStore", "RagWriteError"]