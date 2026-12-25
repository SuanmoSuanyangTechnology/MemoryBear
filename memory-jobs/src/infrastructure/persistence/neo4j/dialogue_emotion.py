"""Read raw Dialogue emotions in a half-open UTC window."""

from datetime import UTC, datetime
from typing import Any

from src.application.ports.emotion_stats import DialogueEmotion
from src.infrastructure.neo4j import Neo4jManager


def _naive_utc(value: Any) -> datetime:
    if hasattr(value, "to_native"):
        value = value.to_native()
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value


class Neo4jDialogueEmotionSource:
    def __init__(self, neo4j: Neo4jManager) -> None:
        self._neo4j = neo4j

    def dialogues(self, user_id: str, start: datetime, end: datetime) -> list[DialogueEmotion]:
        rows = self._neo4j.execute_query(
            """
            MATCH (d:Dialogue)
            WHERE d.end_user_id = $end_user_id
              AND d.emotion IS NOT NULL
              AND d.created_at IS NOT NULL
              AND d.created_at >= $start_dt AND d.created_at < $end_dt
            RETURN d.id AS id, d.created_at AS created_at, d.emotion AS emotion
            """,
            end_user_id=user_id,
            start_dt=start,
            end_dt=end,
        )
        return [
            DialogueEmotion(str(row["id"]), _naive_utc(row["created_at"]), row["emotion"])
            for row in rows
        ]
