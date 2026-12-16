"""Build and upsert one RAG memory document.

Mirrors ``api/app/tasks.py::process_rag_memory``'s document shape:

* ``role_rank`` is derived in the worker (user=0, assistant=1, other=2) so a
  display sort keeps ``dialog_at -> role_rank -> id`` deterministic;
* ``delete_at`` is explicitly null so a re-write resurrects a forgotten row;
* the embedding goes through the shared schema normaliser, which validates the
  dimension and picks the dimension-suffixed field name.

The document id arrives in the payload (a uuid5 derived at dispatch time), so
the store writes it as the ES ``_id`` and a replay overwrites the same row.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from memory_storage_schema import MemoryNodeType, get_index_name, normalize_document

from src.application.ports.write.rag_write import RagMemoryStore

#: Display ordering fallback inside one ``dialog_at``.
ROLE_RANKS = {"user": 0, "assistant": 1}
DEFAULT_ROLE_RANK = 2

REQUIRED_FIELDS = ("id", "content", "end_user_id", "config_id")


def role_rank(role: str) -> int:
    return ROLE_RANKS.get(role, DEFAULT_ROLE_RANK)


def build_rag_document(
    payload: Mapping[str, Any], embedding: list[float]
) -> dict[str, Any]:
    """Normalise one payload + vector into the ES document the API writes."""

    for field in REQUIRED_FIELDS:
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} is required")
    if not embedding:
        raise ValueError("embedding is required")

    role = str(payload.get("role") or "user")
    document = {
        "id": str(payload["id"]),
        "content": str(payload["content"]),
        "role": role,
        "role_rank": role_rank(role),
        "end_user_id": str(payload["end_user_id"]),
        "config_id": str(payload["config_id"]),
        "dialog_at": str(payload.get("dialog_at") or ""),
        "source": str(payload.get("source") or ""),
        "delete_at": None,
        "text_embedding": [float(value) for value in embedding],
    }
    return normalize_document(MemoryNodeType.RAG_MEMORY, document)


class WriteRagMemoryUseCase:
    """Write one RAG document through the store port."""

    def __init__(self, store: RagMemoryStore) -> None:
        self._store = store

    def execute(self, payload: Mapping[str, Any], embedding: list[float]) -> str:
        document = build_rag_document(payload, embedding)
        self._store.upsert(
            index=get_index_name(MemoryNodeType.RAG_MEMORY), document=document
        )
        return document["id"]


__all__ = [
    "DEFAULT_ROLE_RANK",
    "REQUIRED_FIELDS",
    "ROLE_RANKS",
    "WriteRagMemoryUseCase",
    "build_rag_document",
    "role_rank",
]