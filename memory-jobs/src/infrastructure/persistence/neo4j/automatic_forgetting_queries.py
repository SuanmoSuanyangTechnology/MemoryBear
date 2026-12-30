"""Automatic quota-forgetting queries and the graph-side repair journal."""

FORGET_CORE_G_WEIGHT = 0.0


FORGET_CORE_T_WEIGHT = 1.0


T_HALF_LIFE_MS = 2_592_000_000.0


T_CYPHER_EXPR = f"""
CASE
  WHEN created_epoch >= $evaluated_at_ms THEN 1.0
  ELSE 2.0 ^ (- ($evaluated_at_ms - created_epoch) / {T_HALF_LIFE_MS})
END
""".strip()


FORGET_ISO_DATETIME_PATTERN = (
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
    r"(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?$"
)


FORGET_COUNT_ACTIVE_NODES = """
    MATCH (n {end_user_id: $end_user_id})
    WHERE n.delete_at IS NULL
      AND (n:Statement OR n:Chunk OR n:ExtractedEntity)
    RETURN count(n) AS cnt
"""


FORGET_COUNT_AUXILIARY_ACTIVE_NODES = """
    MATCH (n {end_user_id: $end_user_id})
    WHERE n.delete_at IS NULL
      AND (n:MemorySummary OR n:Dialogue)
    RETURN count(n) AS cnt
"""


FORGET_CORE_CANDIDATES = f"""
CALL () {{
    MATCH (c:Chunk {{end_user_id: $end_user_id}})
    WHERE c.delete_at IS NULL
      AND c.topology_score IS NOT NULL
      AND (
          NOT $isolated_only OR NOT EXISTS {{
              MATCH (c)--(related)
              WHERE related <> c
                AND related.end_user_id = $end_user_id
                AND related.delete_at IS NULL
          }}
      )
    WITH c, elementId(c) AS element_id,
         CASE
           WHEN coalesce(toString(c.created_at) =~ $iso_datetime_pattern, false)
           THEN datetime(toString(c.created_at)).epochMillis
           ELSE 0
         END AS created_epoch,
         toFloat(c.topology_score) AS raw_g
    WITH c, element_id, created_epoch,
         CASE
           WHEN raw_g IS NULL OR isNaN(raw_g) THEN 0.0
           WHEN raw_g < 0.0 THEN 0.0
           WHEN raw_g > 1.0 THEN 1.0
           ELSE raw_g
         END AS g
    WITH c, element_id, created_epoch, g
    WHERE g < 1.0
    WITH c, element_id, created_epoch, g, {T_CYPHER_EXPR} AS t
    WITH c, element_id, created_epoch,
         {FORGET_CORE_G_WEIGHT} * g + {FORGET_CORE_T_WEIGHT} * t AS forgetting_activation
    RETURN 'Chunk' AS node_type, element_id, coalesce(c.content, '') AS content,
           forgetting_activation, created_epoch
    ORDER BY forgetting_activation ASC, created_epoch ASC, element_id ASC
    LIMIT $batch_size

    UNION ALL

    MATCH (s:Statement {{end_user_id: $end_user_id}})
    WHERE s.delete_at IS NULL
      AND coalesce(s.is_permanent, false) = false
      AND s.topology_score IS NOT NULL
      AND (
          NOT $isolated_only OR NOT EXISTS {{
              MATCH (s)--(related)
              WHERE related <> s
                AND related.end_user_id = $end_user_id
                AND related.delete_at IS NULL
          }}
      )
    WITH s, elementId(s) AS element_id,
         CASE
           WHEN coalesce(toString(s.created_at) =~ $iso_datetime_pattern, false)
           THEN datetime(toString(s.created_at)).epochMillis
           ELSE 0
         END AS created_epoch,
         toFloat(s.topology_score) AS raw_g
    WITH s, element_id, created_epoch,
         CASE
           WHEN raw_g IS NULL OR isNaN(raw_g) THEN 0.0
           WHEN raw_g < 0.0 THEN 0.0
           WHEN raw_g > 1.0 THEN 1.0
           ELSE raw_g
         END AS g
    WITH s, element_id, created_epoch, g
    WHERE g < 1.0
    WITH s, element_id, created_epoch, g, {T_CYPHER_EXPR} AS t
    WITH s, element_id, created_epoch,
         {FORGET_CORE_G_WEIGHT} * g + {FORGET_CORE_T_WEIGHT} * t AS forgetting_activation
    RETURN 'Statement' AS node_type, element_id, coalesce(s.statement, '') AS content,
           forgetting_activation, created_epoch
    ORDER BY forgetting_activation ASC, created_epoch ASC, element_id ASC
    LIMIT $batch_size

    UNION ALL

    MATCH (e:ExtractedEntity {{end_user_id: $end_user_id}})
    WHERE e.delete_at IS NULL
      AND coalesce(e.extraction_count, 0) < $protection_threshold
      AND e.name <> '用户'
      AND e.topology_score IS NOT NULL
      AND (
          NOT $isolated_only OR NOT EXISTS {{
              MATCH (e)--(related)
              WHERE related <> e
                AND related.end_user_id = $end_user_id
                AND related.delete_at IS NULL
          }}
      )
    WITH e, elementId(e) AS element_id,
         CASE
           WHEN coalesce(toString(e.created_at) =~ $iso_datetime_pattern, false)
           THEN datetime(toString(e.created_at)).epochMillis
           ELSE 0
         END AS created_epoch,
         toFloat(e.topology_score) AS raw_g
    WITH e, element_id, created_epoch,
         CASE
           WHEN raw_g IS NULL OR isNaN(raw_g) THEN 0.0
           WHEN raw_g < 0.0 THEN 0.0
           WHEN raw_g > 1.0 THEN 1.0
           ELSE raw_g
         END AS g
    WITH e, element_id, created_epoch, g
    WHERE g < 1.0
    WITH e, element_id, created_epoch, g, {T_CYPHER_EXPR} AS t
    WITH e, element_id, created_epoch,
         {FORGET_CORE_G_WEIGHT} * g + {FORGET_CORE_T_WEIGHT} * t AS forgetting_activation
    RETURN 'ExtractedEntity' AS node_type, element_id, coalesce(e.name, '') AS content,
           forgetting_activation, created_epoch
    ORDER BY forgetting_activation ASC, created_epoch ASC, element_id ASC
    LIMIT $batch_size
}}
RETURN *
ORDER BY forgetting_activation ASC, created_epoch ASC, element_id ASC
LIMIT $batch_size
"""


FORGET_AUXILIARY_CANDIDATES = """
    MATCH (n {end_user_id: $end_user_id})
    WHERE n.delete_at IS NULL
      AND (n:MemorySummary OR n:Dialogue)
      AND toString(n.created_at) =~ $iso_datetime_pattern
    WITH n, elementId(n) AS element_id,
         datetime(toString(n.created_at)).epochMillis AS created_epoch
    RETURN CASE WHEN n:MemorySummary THEN 'MemorySummary' ELSE 'Dialogue' END AS node_type,
           element_id,
           CASE WHEN n:MemorySummary THEN coalesce(n.content, n.name, '')
                ELSE left(coalesce(n.content, ''), $content_max_len) END AS content,
           created_epoch
    ORDER BY created_epoch ASC, element_id ASC
    LIMIT $batch_size
"""


FORGET_DELETE_AND_JOURNAL = """
UNWIND $candidates AS candidate
MATCH (n {end_user_id: $end_user_id})
WHERE n.delete_at IS NULL
  AND elementId(n) = candidate.element_id
  AND any(label IN labels(n) WHERE label IN $supported_labels)
  AND n.id IS NOT NULL
  AND (NOT n:Statement OR coalesce(n.is_permanent, false) = false)
  AND (NOT n:ExtractedEntity OR (
      coalesce(n.extraction_count, 0) < $protection_threshold
      AND n.name <> '用户'
  ))
  AND (
      NOT (n:Statement OR n:Chunk OR n:ExtractedEntity) OR (
          n.topology_score IS NOT NULL
          AND (
              toFloat(n.topology_score) IS NULL
              OR isNaN(toFloat(n.topology_score))
              OR toFloat(n.topology_score) < 1.0
          )
      )
  )
  AND (
      NOT $require_isolated OR (
          (n:Statement OR n:Chunk OR n:ExtractedEntity)
          AND NOT EXISTS {
              MATCH (n)--(related)
              WHERE related <> n
                AND related.end_user_id = $end_user_id
                AND related.delete_at IS NULL
          }
      )
  )
WITH n, candidate,
     elementId(n) AS element_id,
     toString(n.id) AS node_id,
     head([
         label IN $supported_labels
         WHERE label IN labels(n)
     ]) AS label
SET n.delete_at = datetime($now)
CREATE (journal:AutomaticForgetPending {
    event_id: candidate.event_id,
    subject_id: $end_user_id,
    element_id: element_id,
    node_id: node_id,
    label: label,
    content: candidate.content,
    deleted_at: n.delete_at
})
RETURN journal.event_id AS event_id, element_id, node_id, label
"""
