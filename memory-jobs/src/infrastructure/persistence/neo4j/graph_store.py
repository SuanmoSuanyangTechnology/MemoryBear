"""``GraphStore`` over the synchronous Neo4j graph writer.

The writer functions take the shared ``Neo4jManager`` because the worker runs
``--pool=threads`` and one process-wide client is shared by every thread. The
manager applies ``settings.neo4j_database`` to every session, so the graph write
targets the same database as the rest of the read/write paths. The adapter only
supplies it lazily, so building the composition root opens no connection.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from src.domain.write.graph.models import (
    GraphWriteResult,
    MemoryGraphWriteCommand,
    MemorySummaryNode,
)
from src.infrastructure.persistence.neo4j.graph_writer import (
    write_memory_graph,
    write_memory_summaries,
)


class Neo4jGraphStore:
    """Commit a graph command and its summaries through the shared client."""

    def __init__(self, client_provider: Callable[[], Any]) -> None:
        self._client_provider = client_provider

    def write_graph(self, command: MemoryGraphWriteCommand) -> GraphWriteResult:
        """One transaction: nodes, edges and the dialogue write state."""

        return write_memory_graph(self._client_provider(), command)

    def write_summaries(
        self, summaries: Sequence[MemorySummaryNode]
    ) -> GraphWriteResult:
        """A second transaction, after the graph it summarises is durable."""

        return write_memory_summaries(self._client_provider(), summaries)


__all__ = ["Neo4jGraphStore"]
