"""Parameterized, bounded Neo4j reads for scene communities and summaries."""

from uuid import UUID

from neo4j import Query

from src.infrastructure.cypher.scene_community import (
    COMMUNITIES_QUERY,
    SCENES_QUERY,
)
from src.infrastructure.neo4j import Neo4jManager


class Neo4jRepository:
    def __init__(self, neo4j: Neo4jManager, transaction_timeout: float = 3.0):
        self.neo4j = neo4j
        self.transaction_timeout = transaction_timeout

    async def _read(self, query: str, end_user_id: UUID, limit: int) -> list[dict]:
        return await self.neo4j.read_query(
            Query(query, timeout=self.transaction_timeout),
            end_user_id=str(end_user_id),
            probe_limit=limit,
        )

    async def communities(self, end_user_id: UUID, limit: int) -> list[dict]:
        return await self._read(COMMUNITIES_QUERY, end_user_id, limit)

    async def scenes(self, end_user_id: UUID, limit: int) -> list[dict]:
        return await self._read(SCENES_QUERY, end_user_id, limit)
