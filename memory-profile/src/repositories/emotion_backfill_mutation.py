"""Read repair for the API-owned dialogue emotion projection.

Both writers upsert by dialogue id: an existing row is corrected in place when the
stored dialogue's emotion, owner or timestamp changes. Leaf normalization applies
to every written value.
"""

import logging
from datetime import datetime
from uuid import NAMESPACE_URL, UUID, uuid5

from redbear_model.emotion.contracts import normalize_emotion_leaf
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from src.common.normalization import as_utc_naive
from src.infrastructure.neo4j import Neo4jManager
from src.infrastructure.postgres import PostgresManager
from src.models.references import DialogueEmotionRaw

logger = logging.getLogger(__name__)


class EmotionBackfillMutationRepository:
    def __init__(self, postgres: PostgresManager, neo4j: Neo4jManager) -> None:
        self.postgres = postgres
        self.neo4j = neo4j

    async def latest_created_at(self, user_id: UUID) -> datetime | None:
        async with self.postgres.session() as session:
            return await session.scalar(
                select(func.max(DialogueEmotionRaw.created_at)).where(
                    DialogueEmotionRaw.end_user_id == user_id
                )
            )

    async def backfill(self, user_id: UUID, start: datetime, end: datetime) -> int:
        rows = await self.neo4j.read_query(
            """
            MATCH (d:Dialogue)
            WHERE d.end_user_id = $end_user_id
              AND d.id IS NOT NULL AND d.emotion IS NOT NULL AND d.created_at IS NOT NULL
              AND d.created_at >= $start_dt AND d.created_at < $end_dt
            RETURN d.id AS id, d.created_at AS created_at, d.emotion AS emotion
            """,
            end_user_id=str(user_id),
            start_dt=start,
            end_dt=end,
        )
        if not rows:
            logger.info("Emotion backfill: user=%s window=[%s, %s) scanned=0 upserted=0", user_id, start, end)
            return 0
        values = self._to_values(user_id, rows)
        upserted = 0
        async with self.postgres.session() as session:
            for start_index in range(0, len(values), 1000):
                result = await session.execute(
                    self._upsert_statement(values[start_index : start_index + 1000])
                )
                upserted += result.rowcount
            await session.commit()
        logger.info(
            "Emotion backfill: user=%s window=[%s, %s) scanned=%s upserted=%s",
            user_id, start, end, len(values), upserted,
        )
        return upserted

    @staticmethod
    def _to_values(user_id: UUID, rows: list[dict]) -> list[dict]:
        """Project stored dialogue emotions onto their leaf; unknown values stay verbatim.

        Uses the same IDs and UTC timestamps as the API's scheduled sync, so both
        writers land on one row per dialogue.
        """
        values = []
        for row in rows:
            dialogue_id = str(row["id"])
            created_at = row["created_at"]
            if hasattr(created_at, "to_native"):
                created_at = created_at.to_native()
            if isinstance(created_at, str):
                created_at = datetime.fromisoformat(created_at)
            values.append(
                {
                    "id": uuid5(NAMESPACE_URL, dialogue_id),
                    "dialogue_id": dialogue_id,
                    "end_user_id": user_id,
                    "created_at": as_utc_naive(created_at),
                    "emotion": normalize_emotion_leaf(row["emotion"]) or row["emotion"],
                }
            )
        return values

    @staticmethod
    def _upsert_statement(values: list[dict]):
        """Upsert by dialogue id: a conflicting row takes the latest stored values."""
        stmt = insert(DialogueEmotionRaw).values(values)
        return stmt.on_conflict_do_update(
            index_elements=["id"],
            set_={
                "end_user_id": stmt.excluded.end_user_id,
                "created_at": stmt.excluded.created_at,
                "emotion": stmt.excluded.emotion,
            },
        )
