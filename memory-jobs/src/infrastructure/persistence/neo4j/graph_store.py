"""``GraphStore`` over the synchronous Neo4j graph writer.

The writer functions take a driver because the worker runs ``--pool=threads``
and one process-wide driver is shared by every thread. This adapter only supplies
that driver lazily, so building the composition root opens no connection.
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
    """Commit a graph command and its summaries through the shared driver."""

    def __init__(self, driver: Callable[[], Any]) -> None:
        self._driver = driver

    def write_graph(self, command: MemoryGraphWriteCommand) -> GraphWriteResult:
        """One transaction: nodes, edges and the dialogue write state."""

        return write_memory_graph(self._driver(), command)

    def write_summaries(
        self, summaries: Sequence[MemorySummaryNode]
    ) -> GraphWriteResult:
        """A second transaction, after the graph it summarises is durable."""

        return write_memory_summaries(self._driver(), summaries)


__all__ = ["Neo4jGraphStore"]
