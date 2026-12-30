"""Read active users and persist raw dialogue emotions in short transactions."""

from datetime import datetime
from itertools import batched
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from src.application.ports.emotion_stats import DialogueEmotion
from src.domain.shared.emotion_vocabulary import normalize_emotion_leaf
from src.models import EndUser
from src.models.dialogue_emotion_raw_model import DialogueEmotionRaw


class PostgresEmotionStats:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def active_user_ids(self, since: datetime) -> list[str]:
        query = (
            select(EndUser.id)
            .where(EndUser.write_time.is_not(None), EndUser.write_time >= since)
            .order_by(EndUser.id)
        )
        with self._sessions() as session:
            return [str(uid) for uid in session.scalars(query)]

    def has_dialogue(self, user_id: str, start: datetime, end: datetime) -> bool:
        query = select(
            exists().where(
                DialogueEmotionRaw.end_user_id == UUID(user_id),
                DialogueEmotionRaw.created_at >= start,
                DialogueEmotionRaw.created_at < end,
            )
        )
        with self._sessions() as session:
            return bool(session.scalar(query))

    def upsert(self, user_id: str, rows: list[DialogueEmotion]) -> int:
        if not rows:
            return 0
        uid = UUID(user_id)
        total = 0
        with self._sessions.begin() as session:
            for chunk in batched(rows, 1000):
                stmt = insert(DialogueEmotionRaw).values(
                    [
                        {
                            # Same deterministic key as API backfill and initialization.
                            "id": uuid5(NAMESPACE_URL, row.dialogue_id),
                            "dialogue_id": row.dialogue_id,
                            "end_user_id": uid,
                            "created_at": row.created_at,
                            "emotion": normalize_emotion_leaf(row.emotion) or row.emotion,
                        }
                        for row in chunk
                    ]
                )
                result = session.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["id"],
                        set_={
                            "end_user_id": stmt.excluded.end_user_id,
                            "created_at": stmt.excluded.created_at,
                            "emotion": stmt.excluded.emotion,
                        },
                    )
                )
                total += result.rowcount
        return total
