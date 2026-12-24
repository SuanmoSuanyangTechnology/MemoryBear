"""Run one RAG write unit (redirect -> embed -> ES upsert).

This is the memory-jobs twin of ``api/app/tasks.py::process_rag_memory``. The
payload is the one memory-profile already builds: ``id`` is the uuid5 index id,
and ``end_user_id`` may have been merged while the message waited. The worker
therefore re-resolves the current owner, writes under the same per-user
``memory_write`` lock the API's delete/merge paths use, embeds the text and
upserts the document.

Configuration is read at execution time (never from a producer snapshot): a
model swapped while the unit was queued is the one that runs. A missing config
or embedding model is a deterministic failure — the unit must not write a row
that every vector search would miss.

Failure classes are explicit so the transport can retry only what is safe:

* :class:`RagWriteRejected` — deterministic payload/config problem, no retry;
* :class:`RagWriteBusy` — delete/merge holds the lock, retry with backoff;
* any other exception — transient DB/embedding/ES failure, retry.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from src.application.ports.shared.embedding_model import EmbeddingModel
from src.application.ports.shared.lock import WriteLock
from src.application.ports.write.memory_config import MemoryConfigReader
from src.application.ports.write.owner import WriteOwnerResolver
from src.application.write.rag.rag_write import WriteRagMemoryUseCase

#: Payload fields required by the job.
REQUIRED_FIELDS = ("id", "end_user_id", "config_id", "role", "content")

#: How many times an owner re-resolution may change before giving up (API's
#: ``_RAG_WRITE_LOCK_MAX_ATTEMPTS``).
LOCK_MAX_ATTEMPTS = 3

logger = logging.getLogger(__name__)


class RagWriteRejected(ValueError):
    """The payload/config cannot be written as one RAG memory (no retry)."""


class RagWriteBusy(RuntimeError):
    """Deletion/merge holds the write lock; the task should be retried."""


@dataclass(frozen=True, slots=True)
class RagWriteResult:
    id: str
    end_user_id: str
    status: str = "WRITTEN"

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "id": self.id,
            "end_user_id": self.end_user_id,
        }


@dataclass(frozen=True, slots=True)
class _LockedOwner:
    owner_id: str
    lock: WriteLock | None


def _required_text(payload: Mapping[str, Any], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise RagWriteRejected(f"{field} is required")
    return value.strip()


def _uuid(payload: Mapping[str, Any], field: str) -> uuid.UUID:
    value = _required_text(payload, field)
    try:
        return uuid.UUID(value)
    except (TypeError, ValueError) as exc:
        raise RagWriteRejected(f"{field} must be a uuid") from exc


class WriteRagMemoryPayloadUseCase:
    """Redirect, embed and upsert one RAG payload."""

    def __init__(
        self,
        *,
        write: WriteRagMemoryUseCase,
        owner_resolver: WriteOwnerResolver,
        embedder_factory: Callable[[uuid.UUID, uuid.UUID], EmbeddingModel],
        truncate: Callable[[str], str],
        lock_factory: Callable[[str], WriteLock] | None = None,
        config_reader: MemoryConfigReader | None = None,
    ) -> None:
        self._write = write
        self._owner = owner_resolver
        self._embedder_factory = embedder_factory
        self._truncate = truncate
        self._lock_factory = lock_factory
        self._config_reader = config_reader

    def execute(self, payload: Mapping[str, Any]) -> RagWriteResult:
        document_id = _required_text(payload, "id")
        end_user_id = _uuid(payload, "end_user_id")
        config_id = _required_text(payload, "config_id")
        try:
            uuid.UUID(config_id)
        except (TypeError, ValueError) as exc:
            raise RagWriteRejected("config_id must be a uuid") from exc
        role = _required_text(payload, "role")
        content = payload.get("content")
        if not isinstance(content, str) or not content.strip():
            raise RagWriteRejected("content is required")

        tenant_id, embedding_model_id = self._embedding_slots(config_id)

        locked = self._acquire(end_user_id)
        if locked is None:
            # Owner deleted while queued: writing would resurrect it.
            logger.info(
                "rag write skipped: owner gone id=%s end_user=%s",
                document_id,
                end_user_id,
            )
            return RagWriteResult(
                id=document_id,
                end_user_id=str(end_user_id),
                status="SKIPPED_OWNER_GONE",
            )
        try:
            embedder = self._embedder_factory(embedding_model_id, tenant_id)
            vector = embedder.embed_documents([self._truncate(content)])[0]
            # Embedding takes long enough for auto-renewal to lose the lease.
            # The upsert must not land outside the exclusion that delete/merge
            # rely on, so re-check the lease before committing the write.
            if locked.lock is not None and not locked.lock.is_valid():
                raise RagWriteBusy(f"memory_write lock lost: {locked.owner_id}")
            document = self._write.execute(
                {
                    "id": document_id,
                    "content": content,
                    "role": role,
                    "end_user_id": locked.owner_id,
                    "config_id": config_id,
                    "dialog_at": str(payload.get("dialog_at") or ""),
                    "source": str(payload.get("source") or ""),
                },
                vector,
            )
        finally:
            if locked.lock is not None:
                locked.lock.release()
        return RagWriteResult(id=document, end_user_id=locked.owner_id)

    def _embedding_slots(self, config_id: str) -> tuple[uuid.UUID, uuid.UUID]:
        """Resolve the config's current tenant and embedding model.

        The reader returns both from one snapshot, so the pair is always a
        configuration that actually existed together. A missing config is
        deterministic and rejects the unit; reader failures propagate unchanged
        so the retry policy can retry a transient database error instead of the
        worker acknowledging a memory it never indexed.
        """

        reader = self._config_reader
        if reader is None:
            raise RagWriteRejected("memory config reader is not wired")

        target = reader.embedding_target(config_id)
        if target is None:
            raise RagWriteRejected(f"memory config not found: {config_id}")
        tenant_value, embedding_value = target
        try:
            return uuid.UUID(str(tenant_value)), uuid.UUID(str(embedding_value))
        except (TypeError, ValueError) as exc:
            raise RagWriteRejected("tenant/embedding model id is not a uuid") from exc

    def _acquire(self, end_user_id: uuid.UUID) -> _LockedOwner | None:
        """Resolve -> lock -> re-resolve, exactly like the API's lock protocol.

        The owner can change between resolution and lock acquisition when a
        merge commits concurrently; the second resolution under the lock makes
        the write land on the owner the lock actually covers. ``None`` means
        the owner disappeared (deleted) and the write must be abandoned.
        """

        candidate = str(end_user_id)
        for _ in range(LOCK_MAX_ATTEMPTS):
            owner = self._owner.resolve_active(uuid.UUID(candidate))
            if owner is None:
                return None

            lock = (
                self._lock_factory(str(owner))
                if self._lock_factory is not None
                else None
            )
            if lock is not None and not lock.acquire():
                raise RagWriteBusy(f"memory_write lock timeout: {owner}")

            try:
                confirmed = self._owner.resolve_active(uuid.UUID(candidate))
            except Exception:
                if lock is not None:
                    lock.release()
                raise

            if confirmed == owner:
                return _LockedOwner(str(owner), lock)

            if lock is not None:
                lock.release()
            if confirmed is None:
                return None
            candidate = str(confirmed)

        raise RagWriteBusy(f"memory_write owner kept changing: {end_user_id}")


__all__ = [
    "LOCK_MAX_ATTEMPTS",
    "REQUIRED_FIELDS",
    "RagWriteBusy",
    "RagWriteRejected",
    "RagWriteResult",
    "WriteRagMemoryPayloadUseCase",
]