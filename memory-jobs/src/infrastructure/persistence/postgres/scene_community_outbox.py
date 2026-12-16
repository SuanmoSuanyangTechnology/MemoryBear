"""Enqueue the original projection events after Neo4j commits."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from src.application.ports.scene_community import (
    OutboxEnqueueError,
    SceneCommunityOutbox,
    SceneOutboxEvent,
)
from src.infrastructure.postgres import PostgresManager
from src.models.scene_community_model import OutboxEvent


class OutboxConflictError(RuntimeError):
    pass


class SqlAlchemySceneCommunityOutbox(SceneCommunityOutbox):
    def __init__(self, postgres: PostgresManager) -> None:
        self._postgres = postgres

    def enqueue_many(self, inputs: list[SceneOutboxEvent]) -> None:
        if not inputs:
            return
        try:
            self._enqueue_many(inputs)
        except Exception as exc:
            reason = type(exc).__name__
            status = getattr(exc, "status_code", None)
            if isinstance(status, int):
                reason += f" (HTTP {status})"
            raise OutboxEnqueueError([item.id for item in inputs], reason[:4096]) from None

    def _enqueue_many(self, inputs: list[SceneOutboxEvent]) -> None:
        events = OutboxEvent.__table__
        unique = {}
        for item in inputs:
            if item.id in unique and unique[item.id] != item:
                raise OutboxConflictError("Conflicting event ID in batch")
            unique[item.id] = item
        ordered = sorted(unique.values(), key=lambda item: item.id.int)
        with self._postgres.session() as session:
            for offset in range(0, len(ordered), 1000):
                chunk = ordered[offset : offset + 1000]
                session.execute(
                    insert(events)
                    .values(
                        [
                            {
                                "id": item.id,
                                "label": item.label.value,
                                "node_id": item.node_id,
                                "operation": item.operation.value,
                            }
                            for item in chunk
                        ]
                    )
                    .on_conflict_do_nothing(index_elements=[events.c.id])
                )
                rows = (
                    session.execute(
                        select(
                            events.c.id, events.c.label, events.c.node_id, events.c.operation
                        ).where(events.c.id.in_([item.id for item in chunk]))
                    )
                    .mappings()
                    .all()
                )
                if len(rows) != len(chunk):
                    raise RuntimeError("Event removed during idempotency verification")
                for row in rows:
                    item = unique[row["id"]]
                    if (row["label"], row["node_id"], row["operation"]) != (
                        item.label.value,
                        item.node_id,
                        item.operation.value,
                    ):
                        raise OutboxConflictError("Event ID already has different business fields")
