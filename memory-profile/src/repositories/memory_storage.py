"""Graph queries for the memory-storage module."""

from __future__ import annotations

import logging

from sqlalchemy import select

from src.infrastructure.cypher.entity import (
    ASSISTANT_ENTITY_ALIASES_QUERY,
    ENTITY_EMOTIONS_QUERY,
    ENTITY_TIMELINE_EVENTS_QUERY,
    ENTITY_TIMELINE_QUERY,
    INTERACTION_ENTITY_QUERY,
    MEMORY_USER_ENTITIES_QUERY,
)
from src.infrastructure.cypher.graph import (
    FORGET_COUNT_ACTIVE_NODES,
    INTERACTION_ASSOCIATIVE_QUERY,
    INTERACTION_USER_QUERY,
    MANUAL_DELETE_TARGET_QUERY,
    MEMORY_NODE_OWNER_QUERY,
    SEARCH_FOR_ALL_BATCH,
    build_manual_delete_query,
)
from src.infrastructure.cypher.memory_summary import (
    SUMMARY_EMOTIONS_QUERY,
    SUMMARY_TIMELINE_QUERY,
)
from src.infrastructure.cypher.statement import (
    STATEMENT_EMOTIONS_QUERY,
    STATEMENT_TIMELINE_QUERY,
)
from src.infrastructure.neo4j import Neo4jManager
from src.storage.custom.end_user_delete import delete_end_user_memory_nodes
from src.storage.enums import MemoryNodeType
from src.storage.outbox.exceptions import OutboxEnqueueError
from src.storage.outbox.producer import enqueue_events
from src.storage.outbox.types import OutboxEventInput, OutboxOperation

logger = logging.getLogger(__name__)


class MemoryStorageRepository:
    def __init__(self, neo4j: Neo4jManager, postgres=None, elasticsearch=None):
        self.neo4j = neo4j
        self.postgres = postgres
        self.elasticsearch = elasticsearch

    async def owner(self, element_id):
        rows = await self.neo4j.read_query(
            MEMORY_NODE_OWNER_QUERY,
            id=element_id,
        )
        return rows[0]["end_user_id"] if rows else None

    async def events(self, element_id):
        return await self.neo4j.read_query(ENTITY_TIMELINE_EVENTS_QUERY, id=element_id)

    async def timeline(self, element_id, label):
        if label == "Statement":
            query = STATEMENT_TIMELINE_QUERY
        elif label == "ExtractedEntity":
            query = ENTITY_TIMELINE_QUERY
        else:
            query = SUMMARY_TIMELINE_QUERY
        return await self.neo4j.read_query(query, id=element_id)

    async def user_entities(self, end_user_id):
        return await self.neo4j.read_query(
            MEMORY_USER_ENTITIES_QUERY,
            end_user_id=end_user_id,
        )

    async def emotions(self, element_id, label):
        query = {
            "Statement": STATEMENT_EMOTIONS_QUERY,
            "ExtractedEntity": ENTITY_EMOTIONS_QUERY,
        }.get(label, SUMMARY_EMOTIONS_QUERY)
        return await self.neo4j.read_query(query, id=element_id)

    async def interaction_entity(self, element_id):
        return await self.neo4j.read_query(INTERACTION_ENTITY_QUERY, id=element_id)

    async def interaction_user(self, end_user_id):
        return await self.neo4j.read_query(INTERACTION_USER_QUERY, end_user_id=end_user_id)

    async def interaction_associative(self, element_id, user_id):
        return await self.neo4j.read_query(INTERACTION_ASSOCIATIVE_QUERY, id=element_id, user_id=user_id)

    async def execute_query(self, query, **params):
        driver = await self.neo4j.driver()
        async with driver.session(database=self.neo4j.database) as session:
            result = await session.run(query, **params)
            return [record.data() async for record in result]

    async def execute_validated_write_query(self, query, validator, **params):
        driver = await self.neo4j.driver()
        async with driver.session(database=self.neo4j.database) as session:

            async def execute(tx):
                result = await tx.run(query, **params)
                rows = [record.data() async for record in result]
                return validator(rows)

            return await session.execute_write(execute)

    async def enqueue_many(self, events):
        import sqlalchemy as sa
        from sqlalchemy.dialects.postgresql import insert

        from src.common.datetime_utils import utcnow_naive

        table = sa.table(
            "memory_storage_outbox_events",
            sa.column("id", sa.UUID),
            sa.column("label"),
            sa.column("node_id"),
            sa.column("operation"),
            sa.column("created_at"),
            sa.column("updated_at"),
        )
        now = utcnow_naive()
        async with self.postgres.session() as session:
            for offset in range(0, len(events), 1000):
                chunk = events[offset : offset + 1000]
                await session.execute(
                    insert(table)
                    .values(
                        [
                            dict(
                                id=e.id,
                                label=e.label.value,
                                node_id=e.node_id,
                                operation=e.operation.value,
                                created_at=now,
                                updated_at=now,
                            )
                            for e in chunk
                        ]
                    )
                    .on_conflict_do_nothing(index_elements=[table.c.id])
                )
                rows = (
                    (
                        await session.execute(
                            sa.select(
                                table.c.id, table.c.label, table.c.node_id, table.c.operation
                            ).where(table.c.id.in_([e.id for e in chunk]))
                        )
                    )
                    .mappings()
                    .all()
                )
                expected = {e.id: (e.label.value, e.node_id, e.operation.value) for e in chunk}
                if len(rows) != len(expected) or any(
                    expected[row["id"]] != (row["label"], row["node_id"], row["operation"])
                    for row in rows
                ):
                    raise RuntimeError("Outbox idempotency verification failed")
            await session.commit()
        return [e.id for e in events]

    async def delete_user_graph(self, end_user_id):
        return await delete_end_user_memory_nodes(end_user_id, client=self, outbox_repository=self)

    async def delete_user_rag(self, end_user_id):
        client = await self.elasticsearch.client()
        result = await client.delete_by_query(
            index="rag_memory_current",
            query={"term": {"end_user_id": end_user_id}},
            conflicts="proceed",
            refresh=True,
            slices="auto",
        )
        if (
            result.get("timed_out")
            or result.get("failures")
            or int(result.get("deleted", 0)) < int(result.get("total", 0))
        ):
            raise RuntimeError("RAG deletion incomplete")
        return int(result.get("deleted", 0))

    async def deletion_workspace(self, end_user_id):
        from src.models.references import EndUser, Workspace

        async with self.postgres.session() as session:
            return (await session.execute(
                select(Workspace.id, Workspace.storage_type)
                .join(EndUser, EndUser.workspace_id == Workspace.id)
                .where(EndUser.id == end_user_id)
            )).first()

    async def finalize_user_delete(self, user_id, workspace_id):
        import sqlalchemy as sa

        from src.models.references import EndUser

        async with self.postgres.session() as session:
            result = await session.execute(
                sa.update(EndUser)
                .where(EndUser.id == user_id, EndUser.workspace_id == workspace_id)
                .values(memory_count=0, is_active=False)
            )
            await session.commit()
            return bool(result.rowcount)

    async def manual_delete(self, element_id, end_user_id, operator):
        from uuid import UUID

        rows = await self.execute_query(
            MANUAL_DELETE_TARGET_QUERY,
            id=element_id,
            owner=end_user_id,
            labels=[label.value for label in MemoryNodeType],
        )
        if not rows:
            return False
        if len(rows) != 1:
            raise ValueError("elementId resolved to multiple memory nodes")
        target = rows[0]
        labels = [
            label
            for label in target["labels"]
            if label in {label.value for label in MemoryNodeType}
        ]
        if len(labels) != 1:
            raise ValueError("memory node must have exactly one supported storage label")
        if target["node_id"] is None or not str(target["node_id"]).strip():
            raise ValueError("memory node is missing its business id")
        label = MemoryNodeType(labels[0])
        node_id = str(target["node_id"])
        content = str(
            target.get("content")
            or target.get("statement")
            or target.get("text")
            or target.get("name")
            or target.get("preference_text_all")
            or ""
        )

        def validate(rows):
            if len(rows) > 1 or (rows and rows[0]["node_id"] != node_id):
                raise RuntimeError("Manual deletion returned unexpected identity")
            return rows

        deleted = await self.execute_validated_write_query(
            build_manual_delete_query(label.value),
            validate,
            node_id=node_id,
            owner=end_user_id,
        )
        if not deleted:
            return False
        event = OutboxEventInput(label=label, node_id=node_id, operation=OutboxOperation.DELETE)
        try:
            await enqueue_events([event], repository=self)
        except OutboxEnqueueError:
            try:
                await self.write_delete_audit(
                    element_id, UUID(end_user_id), label.value, content, operator
                )
            except Exception:
                logger.exception(
                    "Audit persistence failed after committed deletion and Outbox failure"
                )
            raise
        await self.write_delete_audit(element_id, UUID(end_user_id), label.value, content, operator)
        return True

    async def write_delete_audit(self, element_id, user_id, label, content, operator):
        from uuid import uuid4

        import sqlalchemy as sa

        from src.common.datetime_utils import utcnow_naive

        table = sa.table(
            "memory_forget_log",
            sa.column("id", sa.UUID),
            sa.column("end_user_id", sa.UUID),
            sa.column("node_id"),
            sa.column("node_type"),
            sa.column("content"),
            sa.column("trigger"),
            sa.column("reason"),
            sa.column("recoverable"),
            sa.column("operator", sa.UUID),
            sa.column("delete_at"),
            sa.column("is_recovered"),
        )
        async with self.postgres.session() as session:
            await session.execute(
                sa.insert(table).values(
                    id=uuid4(),
                    end_user_id=user_id,
                    node_id=element_id,
                    node_type=label,
                    content=content,
                    trigger=1,
                    reason="manual",
                    recoverable=False,
                    operator=operator,
                    delete_at=utcnow_naive(),
                    is_recovered=False,
                )
            )
            await session.commit()

    async def sync_count(self, user_id):
        import sqlalchemy as sa

        from src.models.references import EndUser

        result = await self.neo4j.read_query(
            SEARCH_FOR_ALL_BATCH, end_user_ids=[str(user_id)]
        )
        node_count = int(result[0]["total"]) if result else 0
        result = await self.neo4j.read_query(
            FORGET_COUNT_ACTIVE_NODES, end_user_id=str(user_id)
        )
        memory_node_count = result[0]["cnt"] if result else 0
        async with self.postgres.session() as session:
            await session.execute(
                sa.update(EndUser).where(EndUser.id == user_id).values(memory_count=node_count)
            )
            await session.commit()
        return node_count, memory_node_count

    async def assistant_aliases(self, end_user_id, names):
        try:
            rows = await self.neo4j.read_query(
                ASSISTANT_ENTITY_ALIASES_QUERY,
                end_user_id=end_user_id,
                names=names,
            )
            return {alias.strip().lower() for row in rows for alias in (row.get("aliases") or [])}
        except Exception:
            logger.warning("Failed to load assistant aliases", exc_info=True)
            return set()
