"""Emotion evidence from the existing synchronous graph client."""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from src.domain.shared.clock import to_iso_z
from src.domain.shared.emotion_vocabulary import (
    PRIMARY_EMOTION_CODES,
    normalize_emotion_leaf,
    primary_of,
)
from src.infrastructure.neo4j import Neo4jManager

logger = logging.getLogger(__name__)


class Neo4jEmotionSource:
    def __init__(self, neo4j: Neo4jManager) -> None:
        self.neo4j = neo4j

    def emotion_context(self, user_id: str) -> dict[str, Any]:
        time_range = "30d"
        for days in (30, 90):
            rows = self._recent_emotions(user_id, days, format_in_neo4j=True)
            if rows:
                time_range = f"{days}d"
                break
        return {
            "emotions": rows,
            "time_range": time_range,
            "all_counts": {} if rows else self._all_counts(user_id),
            "user_profile": {"interests": self._interests(user_id, include_deleted=False)},
        }

    def background_emotion_context(self, user_id: str) -> dict[str, Any]:
        rows = self._background_emotions_in_range(user_id, 30)
        time_range = "30d"
        if not rows:
            time_range = "90d"
            rows = self._background_emotions_in_range(user_id, 90)
        counts: dict[str, int] = {}
        if not rows:
            try:
                counts = self._background_counts(user_id)
            except Exception:
                logger.warning("Emotion tag statistics unavailable user=%s", user_id, exc_info=True)
        try:
            interests = self._interests(user_id, include_deleted=True)
        except Exception:
            logger.warning("Emotion profile interests unavailable user=%s", user_id, exc_info=True)
            interests = ["未知"]
        return {
            "emotions": rows,
            "time_range": time_range,
            "all_counts": counts,
            "user_profile": {"interests": interests},
        }

    def _recent_emotions(
        self, user_id: str, days: int, *, format_in_neo4j: bool
    ) -> list[dict[str, Any]]:
        rows = self.neo4j.execute_query(
            """
            MATCH (s:Statement {end_user_id:$uid})
            WHERE s.delete_at IS NULL AND s.emotion_type IS NOT NULL
              AND s.created_at IS NOT NULL AND datetime(s.created_at) >= datetime($start)
            RETURN s.emotion_type AS emotion_type, s.emotion_intensity AS emotion_intensity,
                   CASE WHEN $format_in_neo4j THEN toString(s.created_at)
                        ELSE s.created_at END AS created_at
            ORDER BY datetime(s.created_at) ASC
            """,
            uid=user_id,
            start=(datetime.now(UTC) - timedelta(days=days)).isoformat(),
            format_in_neo4j=format_in_neo4j,
        )
        return [
            {**row, "emotion_type": leaf}
            for row in rows
            if (leaf := normalize_emotion_leaf(row["emotion_type"]))
        ]

    def _background_emotions_in_range(self, user_id: str, days: int) -> list[dict[str, Any]]:
        try:
            rows = self._recent_emotions(user_id, days, format_in_neo4j=False)
            for row in rows:
                created_at = row["created_at"]
                if hasattr(created_at, "to_native"):
                    created_at = created_at.to_native()
                row["created_at"] = (
                    to_iso_z(created_at) if isinstance(created_at, datetime) else str(created_at)
                )
            return rows
        except Exception:
            logger.warning(
                "Emotion evidence unavailable user=%s days=%s", user_id, days, exc_info=True
            )
            return []

    def _all_counts(self, user_id: str) -> dict[str, int]:
        rows = self.neo4j.execute_query(
            """
            MATCH (s:Statement {end_user_id:$uid})
            WHERE s.delete_at IS NULL AND s.emotion_type IS NOT NULL
            RETURN s.emotion_type AS type, count(*) AS count
            """,
            uid=user_id,
        )
        counts: dict[str, int] = {}
        for row in rows:
            primary = primary_of(row["type"])
            if primary is not None:
                counts[primary] = counts.get(primary, 0) + int(row["count"])
        return counts

    def _background_counts(self, user_id: str) -> dict[str, int]:
        counts = self._all_counts(user_id)
        return dict.fromkeys(PRIMARY_EMOTION_CODES, 0) | counts if counts else {}

    def _interests(self, user_id: str, *, include_deleted: bool) -> list[str]:
        entities = self.neo4j.execute_query(
            """
            MATCH (e:ExtractedEntity {end_user_id:$uid})
            WHERE $include_deleted OR e.delete_at IS NULL
            RETURN e.name AS name, e.entity_type AS type ORDER BY e.created_at DESC LIMIT 20
            """,
            uid=user_id,
            include_deleted=include_deleted,
        )
        return (
            [row["name"] for row in entities if row["type"] in ("INTEREST", "HOBBY")][:5]
            or ["未知"]
        )
