_SHORT_TERM_ELIGIBLE_STATEMENTS = """
MATCH (s:Statement)
WHERE s.end_user_id IN $end_user_ids
  AND s.delete_at IS NULL
  AND s.speaker = 'user'
  AND s.is_permanent = false
  AND s.id IS NOT NULL
  AND CASE WHEN valueType(s.statement) = 'STRING NOT NULL'
           THEN trim(s.statement) <> '' ELSE false END
WITH s,
     CASE WHEN s.valid_at IS NULL THEN true
          WHEN valueType(s.valid_at) = 'STRING NOT NULL' THEN trim(s.valid_at) = ''
          ELSE false END AS start_missing,
     CASE WHEN s.invalid_at IS NULL THEN true
          WHEN valueType(s.invalid_at) = 'STRING NOT NULL' THEN trim(s.invalid_at) = ''
          ELSE false END AS end_missing,
     CASE WHEN valueType(s.valid_at) = 'ZONED DATETIME NOT NULL'
          THEN datetime({datetime: s.valid_at, timezone: 'UTC'}) END AS original_start,
     CASE WHEN valueType(s.invalid_at) = 'ZONED DATETIME NOT NULL'
          THEN datetime({datetime: s.invalid_at, timezone: 'UTC'}) END AS end_at,
     CASE WHEN valueType(s.dialog_at) = 'ZONED DATETIME NOT NULL'
          THEN datetime({datetime: s.dialog_at, timezone: 'UTC'})
          WHEN valueType(s.created_at) = 'ZONED DATETIME NOT NULL'
          THEN datetime({datetime: s.created_at, timezone: 'UTC'})
          END AS mentioned_at
WHERE (start_missing OR original_start IS NOT NULL)
  AND (end_missing OR end_at IS NOT NULL)
WITH s, end_at, mentioned_at, start_missing AND end_missing AS is_time_unspecified,
     CASE WHEN start_missing AND end_missing THEN mentioned_at
          ELSE original_start END AS start_at
WHERE CASE
    WHEN start_at IS NOT NULL AND end_at IS NOT NULL THEN
        start_at <= end_at AND (
            (start_at >= $window_start AND start_at <= $window_end)
            OR (end_at >= $window_start AND end_at <= $window_end)
            OR (start_at <= $now AND $now <= end_at
                AND end_at <= start_at + duration({hours: 168}))
        )
    WHEN start_at IS NOT NULL THEN
        start_at >= $window_start AND start_at <= $window_end
    WHEN end_at IS NOT NULL THEN
        end_at >= $window_start AND end_at <= $window_end
    ELSE false
END
"""


SHORT_TERM_COUNT_QUERY = (
    _SHORT_TERM_ELIGIBLE_STATEMENTS
    + """
RETURN count(DISTINCT s.id) AS total
"""
)


FALLBACK_STATISTICS_QUERY = """
UNWIND $end_user_ids AS end_user_id
CALL (end_user_id) {
    OPTIONAL MATCH (entity:ExtractedEntity {end_user_id: end_user_id})
    WHERE entity.delete_at IS NULL
      AND entity.is_explicit_memory = true
    RETURN count(DISTINCT entity) AS explicit_entity_count
}
CALL (end_user_id) {
    OPTIONAL MATCH (statement:Statement {end_user_id: end_user_id})
    WHERE statement.delete_at IS NULL
      AND statement.emotion_type IS NOT NULL
    RETURN count(DISTINCT statement) AS emotional_count
}
RETURN sum(explicit_entity_count) AS explicit_entity_count,
       sum(emotional_count) AS emotional_count
"""

EXPLICIT_MEMORY_COUNTS = """
UNWIND $end_user_ids AS user_id
CALL {
    WITH user_id
    OPTIONAL MATCH (u:ExtractedEntity {end_user_id: user_id})
    WHERE u.delete_at IS NULL
      AND (u.entity_type = '用户' OR toLower(u.name) IN ['用户', '我', 'user', 'i'])
    RETURN collect(u) AS users
}
CALL {
    WITH user_id, users
    UNWIND users AS u
    OPTIONAL MATCH (u)--(e)--(m:MemorySummary)
    WHERE e.delete_at IS NULL AND m.delete_at IS NULL
      AND e.end_user_id = user_id AND m.end_user_id = user_id
    RETURN collect(DISTINCT {text: m.content, created_at: m.created_at}) AS summaries
}
CALL {
    WITH user_id
    MATCH (s:ExtractedEntity {end_user_id: user_id})
    WHERE s.is_explicit_memory = true
      AND s.delete_at IS NULL
    RETURN count(s) AS semantic_count
}
RETURN user_id AS end_user_id, size(users) AS user_entity_count,
       [u IN users WHERE u.event_timeline IS NOT NULL | u.event_timeline] AS event_timelines,
       summaries, semantic_count
"""

COMMUNITY_COUNT_QUERY = """
MATCH (c:SceneCommunity)
WHERE c.end_user_id IN $ids AND c.delete_at IS NULL
RETURN count(c) AS total
"""
