"""Queries centered on extracted entities."""

# 统计指定用户未删除的显式语义记忆（ExtractedEntity，is_explicit_memory = true）数量。
SEMANTIC_EXPLICIT_COUNT_QUERY = """MATCH (n:ExtractedEntity)
            WHERE n.end_user_id=$end_user_id AND n.delete_at IS NULL
              AND n.is_explicit_memory=true
            RETURN count(n) AS count"""


# 统计指定用户未删除的 ExtractedEntity 总数。
SHORT_MEMORY_ENTITY_COUNT_QUERY = (
    "MATCH (n:ExtractedEntity) WHERE n.end_user_id = $end_user_id "
    "AND n.delete_at is NULL RETURN COUNT(n) AS num"
)


# 兴趣实体候选：从用户语句（speaker 为空或 user）经 REFERENCES_ENTITY 统计 ExtractedEntity 被引用的
# 次数，
# 过滤空名称、排除名单及 ISO/Unix 时间戳类名称，按频次倒序返回候选实体。
INTEREST_ENTITY_CANDIDATES = """
MATCH (s:Statement)-[:REFERENCES_ENTITY]->(e:ExtractedEntity)
WHERE s.end_user_id = $id
  AND e.end_user_id = $id
  AND s.delete_at IS NULL
  AND e.delete_at IS NULL
  AND e.id IS NOT NULL
  AND e.name IS NOT NULL
  AND (
    s.speaker IS NULL
    OR toLower(trim(toString(s.speaker))) = 'user'
  )
WITH e.id AS entity_id,
     trim(toString(e.name)) AS name,
     coalesce(toString(e.entity_type), '') AS entity_type,
     count(DISTINCT s.id) AS frequency
WHERE name <> ''
  AND NOT (toLower(name) IN $excluded_names)
  AND NOT name =~ $iso_datetime_pattern
  AND NOT name =~ $unix_timestamp_pattern
RETURN entity_id, name, entity_type, frequency
ORDER BY frequency DESC, toLower(name) ASC, entity_id ASC
LIMIT $limit
"""


# 按名称聚合指定用户的实体标签频次：排除 entity_type 为“生命体”、名称为空及排除名单中的实体，
# 按频次倒序取前 $limit 条。
RAW_ENTITY_TAGS_QUERY = (
    "MATCH (e:ExtractedEntity) "
    "WHERE e.end_user_id = $id AND e.delete_at IS NULL "
    "AND e.entity_type <> '生命体' "
    "AND e.name IS NOT NULL AND NOT e.name IN $names_to_exclude "
    "RETURN e.name AS name, count(e) AS frequency "
    "ORDER BY frequency DESC "
    "LIMIT $limit"
)


# 画像顶部实体：按名称聚合频次，可按 $end_user_id 过滤（为 NULL 时不过滤用户），
# 排除 entity_type 为“生命体”、名称为空及排除名单中的名称，按频次倒序取前 $limit 条。
TOP_PROFILE_ENTITIES_QUERY = (
    "MATCH (e:ExtractedEntity) "
    "WHERE ($end_user_id IS NULL OR e.end_user_id = $end_user_id) "
    "AND e.delete_at IS NULL "
    "AND e.entity_type <> '生命体' "
    "AND e.name IS NOT NULL "
    "AND NOT e.name IN $names_to_exclude "
    "RETURN e.name AS name, count(e) AS frequency "
    "ORDER BY frequency DESC LIMIT $limit"
)


# 按用户及实体名称批量更新 ExtractedEntity 的 aliases 与 updated_at。
UPDATE_USER_ENTITY_ALIASES_QUERY = """
MATCH (n:ExtractedEntity)
WHERE n.end_user_id = $end_user_id
  AND n.name IN $names
SET n.aliases = $aliases,
    n.updated_at = $updated_at
RETURN toString(n.id) AS node_id
"""

# 按 elementId 查询 ExtractedEntity 的事件时间线字段
ENTITY_TIMELINE_EVENTS_QUERY = """
MATCH (e:ExtractedEntity)
WHERE elementId(e) = $id
  AND e.delete_at IS NULL
RETURN e.name AS entity_name,
       e.entity_type AS entity_type,
       e.description_summary AS description_summary,
       e.event_timeline AS event_timeline
"""

# 按 elementId 查询 ExtractedEntity 的事件时间线字段，对应Memory_Timeline_ExtractedEntity 查询语句
ENTITY_TIMELINE_QUERY = """
MATCH (n)-[r1]-(e)-[r2]-(ms)
WHERE elementId(n) = $id
  AND (ms:ExtractedEntity OR ms:MemorySummary)
  AND n.delete_at IS NULL
  AND e.delete_at IS NULL
  AND ms.delete_at IS NULL
  AND e.end_user_id = n.end_user_id
  AND ms.end_user_id = n.end_user_id

RETURN
  collect(
    DISTINCT
    CASE
      WHEN ms:ExtractedEntity THEN {
        text: ms.name,
        created_at: ms.created_at,
        type: "情景记忆"
      }
    END
  ) AS ExtractedEntity,

  collect(
    DISTINCT
    CASE
      WHEN ms:MemorySummary THEN {
        text: ms.content,
        created_at: ms.created_at,
        type: "长期沉淀"
      }
    END
  ) AS MemorySummary,

  collect(
    DISTINCT {
      text: e.statement,
      created_at: e.created_at,
      type: "情绪记忆"
    }
  ) AS statement;
"""

# 按 elementId 查询 ExtractedEntity 的情绪记忆字段，对应Memory_Space_Emotion_ExtractedEntity 查询语
# 句
ENTITY_EMOTIONS_QUERY = """
MATCH (n)-[]-(e)
WHERE elementId(n) = $id
  AND n.delete_at IS NULL
  AND e.delete_at IS NULL
  AND e.end_user_id = n.end_user_id
  AND EXISTS {
    MATCH (e)-[]-(ms:ExtractedEntity)
    WHERE ms.delete_at IS NULL AND ms.end_user_id = n.end_user_id
  }
RETURN DISTINCT
  e.emotion_intensity AS emotion_intensity,
  e.created_at        AS created_at,
  e.emotion_type      AS emotion_type,
  e.statement         AS statement;
"""

# 查询指定节点（需为未删除的 Person 实体）相邻未删除节点后，
# 返回该 Person 实体的名称与所属用户 id（去重）。
# 对应Memory_Space_Entity 查询语句
INTERACTION_ENTITY_QUERY = """
MATCH (n)-[]-(m)
WHERE elementId(m) = $id AND  m.entity_type = "Person"
  AND n.delete_at IS NULL
  AND m.delete_at IS NULL
RETURN
DISTINCT m.name as name,m.end_user_id as end_user_id
"""


# 查询指定用户的“用户”实体节点（未删除，entity_type 为“用户”或名称匹配 用户/我/user/i），
# 最多返回 2 条 elementId。
MEMORY_USER_ENTITIES_QUERY = (
    "MATCH (e:ExtractedEntity {end_user_id: $end_user_id}) "
    "WHERE e.delete_at IS NULL AND (e.entity_type = '用户' "
    "OR toLower(e.name) IN ['用户', '我', 'user', 'i']) "
    "RETURN elementId(e) AS element_id LIMIT 2"
)


# 按用户及实体名称列表查询 ExtractedEntity 的 aliases。
ASSISTANT_ENTITY_ALIASES_QUERY = (
    "MATCH (e:ExtractedEntity) WHERE e.end_user_id = $end_user_id "
    "AND e.name IN $names RETURN e.aliases AS aliases"
)


# 查询指定用户的全部显式语义记忆（ExtractedEntity，is_explicit_memory = true），按名称升序返回。
SEMANTIC_EXPLICIT_RECORDS_QUERY = """
        MATCH (e:ExtractedEntity)
        WHERE e.end_user_id = $end_user_id
          AND e.delete_at IS NULL
          AND e.is_explicit_memory = true
        RETURN elementId(e) AS id,
               e.name AS name,
               e.entity_type AS entity_type,
               e.description AS core_definition
        ORDER BY e.name ASC
        """


# 按 elementId 与用户查询单条显式语义记忆（ExtractedEntity）的详情：名称、核心定义、
# 详细备注和创建时间。
SEMANTIC_DETAIL_RECORD_QUERY = """
        MATCH (e:ExtractedEntity)
        WHERE elementId(e) = $memory_id
          AND e.end_user_id = $end_user_id
          AND e.delete_at IS NULL
          AND e.is_explicit_memory = true
        RETURN e.name AS name,
               e.description AS core_definition,
               e.example AS detailed_notes,
               e.created_at AS created_at
        """
