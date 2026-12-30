"""Neo4j reads behind the insight and summary prompts."""

from __future__ import annotations

from neo4j import Query

from src.domain.profile.read_models import EntityTag, StatementSample
from src.infrastructure.neo4j import Neo4jManager

#: api ``hot_memory_tags.get_raw_tags_from_db`` 的固定排除名单。
RAW_TAG_EXCLUDED_NAMES = [
    "AI",
    "Caroline",
    "Melanie",
    "Jon",
    "Gina",
    "用户",
    "AI助手",
    "John",
    "Maria",
]


class Neo4jProfileSourceReader:
    """Fallback statements, summary statements and raw entity tags."""

    def __init__(self, neo4j: Neo4jManager) -> None:
        self._neo4j = neo4j

    def backfill_candidates(
        self, user_id: str, cutoff: str, embedding: list[float], terms: list[str], timeout: float,
    ) -> list[str]:
        """读取字段回填截止时间前的有效 Statement，按相关性返回最多 40 条证据。"""
        query = """
MATCH (s:Statement {end_user_id: $user_id})
WHERE s.delete_at IS NULL
  AND CASE WHEN toUpper(trim(coalesce(toString(s.created_at), ''))) IN ['', 'NULL']
           THEN false ELSE datetime(s.created_at) <= datetime($cutoff) END
  AND CASE WHEN toUpper(trim(coalesce(toString(s.invalid_at), ''))) IN ['', 'NULL']
           THEN true ELSE datetime(s.invalid_at) > datetime() END
  AND CASE WHEN toUpper(trim(coalesce(toString(s.expired_at), ''))) IN ['', 'NULL']
           THEN true ELSE datetime(s.expired_at) > datetime() END
WITH s, trim(coalesce(s.statement, s.text, '')) AS content
WHERE content <> ''
WITH s, content, CASE
    WHEN s.statement_embedding IS NOT NULL AND size(s.statement_embedding) = size($embedding)
    THEN vector.similarity.cosine(s.statement_embedding, $embedding)
    WHEN any(term IN $terms WHERE toLower(content) CONTAINS term) THEN 0.5
    ELSE 0.0 END AS relevance
WHERE relevance > 0
RETURN s.id AS id, content
ORDER BY relevance DESC, s.id
LIMIT 40
"""
        rows = self._neo4j.execute_query(
            Query(query, timeout=timeout),
            user_id=user_id,
            cutoff=cutoff,
            embedding=embedding,
            terms=terms,
        )
        return [row["content"] for row in rows]

    def recent_user_statements(
        self, end_user_id: str, statement_types: list[str], limit: int
    ) -> list[str]:
        """Insight fallback input: the user's most recent valid statements."""

        query = """
        MATCH (s:Statement)
        WHERE s.end_user_id = $end_user_id
          AND s.delete_at IS NULL
          AND s.speaker = "user"
          AND coalesce(s.has_unsolved_reference, false) = false
          AND s.stmt_type IN $statement_types
          AND s.statement IS NOT NULL
          AND trim(s.statement) <> ""
        RETURN s.statement AS statement
        ORDER BY s.dialog_at DESC, s.id ASC
        LIMIT $limit
        """
        rows = self._neo4j.execute_query(
            query,
            end_user_id=end_user_id,
            statement_types=statement_types,
            limit=limit,
        )
        return [row["statement"] for row in rows]

    def recent_statements(
        self, end_user_id: str, limit: int
    ) -> list[StatementSample]:
        """Summary input: statement bodies ordered by creation time."""

        query = (
            "MATCH (s:Statement) "
            "WHERE s.end_user_id = $end_user_id AND s.statement IS NOT NULL "
            "AND s.delete_at IS NULL "
            "RETURN s.statement AS statement, s.created_at AS created_at "
            "ORDER BY created_at DESC LIMIT $limit"
        )
        rows = self._neo4j.execute_query(query, end_user_id=end_user_id, limit=limit)
        return [
            StatementSample(
                statement=str(row.get("statement") or ""),
                created_at=row.get("created_at"),
            )
            for row in rows
        ]

    def raw_entity_tags(self, end_user_id: str, limit: int) -> list[EntityTag]:
        """Summary input: frequent entity names before LLM filtering."""

        query = (
            "MATCH (e:ExtractedEntity) "
            "WHERE e.end_user_id = $id AND e.delete_at IS NULL "
            "AND e.entity_type <> '生命体' "
            "AND e.name IS NOT NULL AND NOT e.name IN $names_to_exclude "
            "RETURN e.name AS name, count(e) AS frequency "
            "ORDER BY frequency DESC "
            "LIMIT $limit"
        )
        rows = self._neo4j.execute_query(
            query,
            id=end_user_id,
            limit=limit,
            names_to_exclude=RAW_TAG_EXCLUDED_NAMES,
        )
        return [
            EntityTag(name=str(row["name"]), frequency=int(row["frequency"]))
            for row in rows
        ]
