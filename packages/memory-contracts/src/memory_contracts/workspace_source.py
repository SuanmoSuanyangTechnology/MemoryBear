"""Contracts shared by the core consumers of enterprise workspace storage."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

WORKSPACE_SOURCE_PLUGIN = "memory.workspace_source"
WORKFLOW_CACHE_TTL = 300


class WorkspaceSourceUnavailable(RuntimeError):
    """The owner could not provide an admitted source for this workspace."""


@dataclass(frozen=True, slots=True)
class WorkspaceSource:
    workspace_id: UUID
    storage_type: str
    storage_epoch: int
    source_id: str | None = None

    def for_workflow(self, *, require_rag_id: bool) -> tuple[str, str]:
        if self.storage_type not in {"neo4j", "rag"} or self.storage_epoch < 0:
            raise WorkspaceSourceUnavailable("Invalid workspace storage source")
        if self.storage_type == "rag" and require_rag_id and not self.source_id:
            raise WorkspaceSourceUnavailable("RAG memory source is unavailable")
        source_id = self.source_id if self.storage_type == "rag" and require_rag_id else None
        return self.storage_type, source_id or ""


async def workflow_memory_source(
    source: WorkspaceSource,
    runtime: str,
    *,
    require_rag_id: bool,
    read_cache: Callable[[str], Awaitable[object]],
    write_cache: Callable[..., Awaitable[None]],
) -> tuple[str, str]:
    """Use cached values only after the owner has admitted the current source."""
    storage_type, source_id = source.for_workflow(require_rag_id=require_rag_id)
    cache_source = source.source_id or ""
    key = f"wf_mem_store:v2:{runtime}:{source.workspace_id}:{source.storage_epoch}:{cache_source}"
    expected = {
        "runtime": runtime,
        "storage_epoch": source.storage_epoch,
        "storage_type": storage_type,
        "user_rag_memory_id": source_id,
    }
    if await read_cache(key) != expected:
        await write_cache(key, expected, ttl=WORKFLOW_CACHE_TTL)
    return storage_type, source_id
