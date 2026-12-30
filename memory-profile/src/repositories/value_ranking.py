"""Read end-user ownership and the graph data used by value ranking."""

from datetime import datetime
from typing import Any
from uuid import UUID

from neo4j import Record
from sqlalchemy import select

from src.common.normalization import datetime_to_epoch_ms, to_jsonable
from src.common.timing import now_ms
from src.infrastructure.cypher.statement import (
    LIVE_MEMORY_COUNT_QUERY,
    PERMANENT_MEMORY_COUNT_QUERY,
    PERMANENT_MEMORY_LIST_QUERY,
)
from src.infrastructure.neo4j import Neo4jManager
from src.infrastructure.postgres import PostgresManager
from src.models.references import EndUser, Workspace
from src.schemas.value_ranking import PermanentMemoryItem


class ValueRankingRepository:
    def __init__(self, postgres: PostgresManager, neo4j: Neo4jManager) -> None:
        self.postgres = postgres
        self.neo4j = neo4j

    async def tenant_for_active_user(self, end_user_id: UUID, workspace_id: UUID) -> UUID | None:
        query = (
            select(Workspace.tenant_id)
            .join(EndUser, EndUser.workspace_id == Workspace.id)
            .where(
                EndUser.id == end_user_id,
                EndUser.workspace_id == workspace_id,
                EndUser.is_active.is_(True),
            )
        )
        async with self.postgres.session() as session:
            return await session.scalar(query)

    async def count_permanent(self, end_user_id: str) -> int:
        records = await self._query(PERMANENT_MEMORY_COUNT_QUERY, end_user_id=end_user_id)
        return int(records[0]["used"])

    async def count_live(self, end_user_id: str) -> int:
        records = await self._query(LIVE_MEMORY_COUNT_QUERY, end_user_id=end_user_id)
        return int(records[0]["total"])

    async def list_memories(
        self, end_user_id: str, page: int, pagesize: int
    ) -> list[PermanentMemoryItem]:
        records = await self._query(
            PERMANENT_MEMORY_LIST_QUERY,
            end_user_id=end_user_id,
            evaluated_at_ms=now_ms(),
            skip=(page - 1) * pagesize,
            limit=pagesize,
        )
        items = []
        for record in records:
            item = record.data()
            properties = item["properties"]
            created_at = to_jsonable(properties["created_at"])
            try:
                properties["created_at"] = datetime_to_epoch_ms(
                    datetime.fromisoformat(created_at) if isinstance(created_at, str) else None
                )
            except ValueError:
                properties["created_at"] = None
            items.append(PermanentMemoryItem.model_validate(item))
        return items

    async def _query(self, query: str, **parameters: Any) -> list[Record]:
        # Match the legacy writer routing so a list refilled after PATCH sees the update.
        driver = await self.neo4j.driver()
        records, _, _ = await driver.execute_query(
            query, database_=self.neo4j.database, **parameters
        )
        return records
