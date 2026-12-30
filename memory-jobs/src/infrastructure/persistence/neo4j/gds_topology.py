"""GDS auto-commit queries copied verbatim from the API implementation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from neo4j import Session

from src.application.ports.gds_topology import GdsGraph, GdsGraphProvider
from src.infrastructure.neo4j import Neo4jManager

GDS_GRAPH_BUILD_WITH_AFFECTED_NODES = """
CALL {
    MATCH (source:Statement)
    WHERE source.end_user_id = $end_user_id
      AND source.delete_at IS NULL
      AND source.id IS NOT NULL
      AND (source.name IS NULL OR source.name <> '用户')
    RETURN source
    UNION
    MATCH (source:MemorySummary)
    WHERE source.end_user_id = $end_user_id
      AND source.delete_at IS NULL
      AND source.id IS NOT NULL
      AND (source.name IS NULL OR source.name <> '用户')
    RETURN source
    UNION
    MATCH (source:Chunk)
    WHERE source.end_user_id = $end_user_id
      AND source.delete_at IS NULL
      AND source.id IS NOT NULL
      AND (source.name IS NULL OR source.name <> '用户')
    RETURN source
    UNION
    MATCH (source:ExtractedEntity)
    WHERE source.end_user_id = $end_user_id
      AND source.delete_at IS NULL
      AND source.id IS NOT NULL
      AND (source.name IS NULL OR source.name <> '用户')
    RETURN source
    UNION
    MATCH (source:Perceptual)
    WHERE source.end_user_id = $end_user_id
      AND source.delete_at IS NULL
      AND source.id IS NOT NULL
      AND (source.name IS NULL OR source.name <> '用户')
    RETURN source
}
OPTIONAL MATCH (source)-[r]-(target)
WHERE target.end_user_id = $end_user_id
  AND target.delete_at IS NULL
  AND target.id IS NOT NULL
  AND source <> target
  AND any(label IN labels(target) WHERE label IN [
      'Statement', 'MemorySummary', 'Chunk', 'ExtractedEntity', 'Perceptual'
  ])
  AND (target.name IS NULL OR target.name <> '用户')
  AND elementId(source) < elementId(target)
WITH source, target, count(r) AS parallel_count
WITH
    gds.graph.project(
        $end_user_id,
        source,
        target,
        {relationshipProperties: {weight: toFloat(parallel_count)}},
        {undirectedRelationshipTypes: ['*'], readConcurrency: 1}
    ) AS graph,
    collect(DISTINCT {
        label: head([
            label IN [
                'Statement', 'MemorySummary', 'Chunk',
                'ExtractedEntity', 'Perceptual'
            ]
            WHERE label IN labels(source)
        ]),
        node_id: toString(source.id)
    }) AS affectedNodes
RETURN graph.graphName AS graphName,
       graph.nodeCount AS nodeCount,
       graph.relationshipCount AS relationshipCount,
       graph.projectMillis AS projectMillis,
       affectedNodes
"""

G_SCORE = """
CALL gds.eigenvector.write($end_user_id, {
      relationshipWeightProperty: 'weight',
      scaler: 'Max',
      writeProperty: 'topology_score',
      maxIterations: 200,
      tolerance: 0.00001
  })
"""

CLEAR_GRAPH = """
CALL gds.graph.drop($end_user_id, false)
YIELD graphName
RETURN graphName
"""


class Neo4jGdsGraph(GdsGraph):
    def __init__(self, session: Session) -> None:
        self._session = session

    def _query(self, query: str, end_user_id: str) -> list[dict[str, Any]]:
        result = self._session.run(query, end_user_id=end_user_id)
        rows = result.data()
        result.consume()
        return rows

    def project(self, end_user_id: str) -> list[dict[str, Any]]:
        return self._query(GDS_GRAPH_BUILD_WITH_AFFECTED_NODES, end_user_id)

    def write_scores(self, end_user_id: str) -> list[dict[str, Any]]:
        return self._query(G_SCORE, end_user_id)

    def clear(self, end_user_id: str) -> None:
        self._query(CLEAR_GRAPH, end_user_id)


class Neo4jGdsGraphProvider(GdsGraphProvider):
    def __init__(self, neo4j: Neo4jManager) -> None:
        self._neo4j = neo4j

    @contextmanager
    def open(self) -> Iterator[Neo4jGdsGraph]:
        # The API never selects a database: GDS must use the account's default
        # even when other memory-jobs tasks configure NEO4J_DATABASE. Keep all
        # three queries on one WRITE session, with separate auto-commits.
        with self._neo4j.driver().session(default_access_mode="WRITE") as session:
            yield Neo4jGdsGraph(session)
