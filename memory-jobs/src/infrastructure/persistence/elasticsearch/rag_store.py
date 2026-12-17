"""Elasticsearch adapter for the RAG memory store.

Uses the runtime's one synchronous client (thread-safe, shared by the worker
pool). The write mirrors the API's ``ElasticClient.save_node``: idempotent
``index`` with the document's ``id`` as ``_id``, ``refresh="wait_for"`` so the
caller observes the row once the task returns, and an explicit failure check for
timeouts/shard failures because the client does not raise for every partial
failure.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping

from elasticsearch import Elasticsearch

from src.application.ports.write.rag_write import RagMemoryStore, RagWriteError

logger = logging.getLogger(__name__)


class ElasticsearchRagStore(RagMemoryStore):
    """Idempotent upsert of one RAG document through the shared client."""

    def __init__(self, client_provider: Callable[[], Elasticsearch]) -> None:
        self._client_provider = client_provider

    def upsert(self, *, index: str, document: Mapping[str, object]) -> None:
        client = self._client_provider()
        document_id = str(document["id"])
        try:
            result = client.index(
                index=index,
                id=document_id,
                document=dict(document),
                refresh="wait_for",
            )
        except Exception as exc:  # noqa: BLE001 - surface every client failure
            raise RagWriteError(
                f"failed to index rag document {document_id} into {index}: {exc}"
            ) from exc
        _raise_on_response_failures(result, "index")
        if result.get("result") not in {"created", "updated"}:
            raise RagWriteError(
                "Elasticsearch index acknowledgement missing: "
                f"id={document_id} result={result.get('result')!r}"
            )
        logger.info(
            "rag memory upserted index=%s id=%s role_rank=%s",
            index,
            document_id,
            document.get("role_rank"),
        )


def _raise_on_response_failures(result: Mapping[str, object], operation: str) -> None:
    """Reject a partially successful response instead of reporting a write."""

    if result.get("timed_out"):
        raise RagWriteError(f"Elasticsearch {operation} timed out")
    failures = result.get("failures") or []
    if failures:
        raise RagWriteError(f"Elasticsearch {operation} failures: {failures!r}")
    version_conflicts = int(result.get("version_conflicts", 0) or 0)
    if version_conflicts:
        raise RagWriteError(
            f"Elasticsearch {operation} had {version_conflicts} version conflicts"
        )
    shards = result.get("_shards") or {}
    if isinstance(shards, Mapping) and int(shards.get("failed", 0) or 0):
        raise RagWriteError(
            f"Elasticsearch {operation} shard failures: "
            f"{shards.get('failures', [])!r}"
        )


__all__ = ["ElasticsearchRagStore"]