"""SceneSummary and MemorySummary evidence for implicit profile generation."""

from typing import Any

from src.application.ports.implicit_emotions import ImplicitSummarySource
from src.infrastructure.neo4j import Neo4jManager


class Neo4jImplicitSummarySource(ImplicitSummarySource):
    def __init__(self, neo4j: Neo4jManager) -> None:
        self._neo4j = neo4j

    def summaries(self, end_user_id: str, limit: int) -> list[dict[str, Any]]:
        return self._neo4j.execute_query(
            """
            CALL () {
                MATCH (scene:SceneSummary {end_user_id: $end_user_id})
                RETURN scene
                UNION ALL
                MATCH (scene:MemorySummary {end_user_id: $end_user_id})
                WHERE scene.delete_at IS NULL
                RETURN scene
            }
            WITH scene
            WHERE trim(coalesce(scene.content, '')) <> ''
            RETURN scene.id AS id, scene.uuid AS uuid,
                   scene.content AS content, scene.created_at AS created_at,
                   CASE WHEN scene:SceneSummary THEN 'scene_summary'
                        ELSE 'memory_summary' END AS summary_type
            ORDER BY coalesce(scene.ended_at, scene.created_at) DESC, scene.id ASC
            LIMIT $limit
            """,
            end_user_id=end_user_id,
            limit=limit,
        )
