"""Queries for memory summaries and implicit-profile sources."""

# 拼接 MemorySummary 查询条件子句（长期沉淀）。
def build_episodic_where(
    *, filter_dates: bool, filter_type: bool, match_translated_type: bool
) -> str:
    clauses = ["s.end_user_id = $end_user_id", "s.delete_at IS NULL"] # 固定条件
    if filter_dates:
        clauses.append(
            "datetime(s.created_at) >= datetime($start_iso) "
            "AND datetime(s.created_at) <= datetime($end_iso)"
        )
    # 类型过滤二选一    
    if match_translated_type:
        clauses.append("(s.memory_type = $episodic_type OR s.memory_type = $chinese_type)")
    elif filter_type:
        clauses.append("s.memory_type = $episodic_type")
    return " AND ".join(clauses)


# 统计指定用户未删除的 MemorySummary（长期沉淀）总数。
EPISODIC_MEMORY_COUNT_QUERY = """MATCH (n:MemorySummary)
            WHERE n.end_user_id=$end_user_id AND n.delete_at IS NULL
            RETURN count(n) AS count"""

# 按 elementId 查询 MemorySummary 的事件时间线字段，对应Memory_Timeline_MemorySummary 查询语句
SUMMARY_TIMELINE_QUERY = """
MATCH (n)-[r1]-(e)-[r2]-(ms)
WHERE elementId(n) = $id
  AND (ms:MemorySummary OR ms:ExtractedEntity)
  AND e.end_user_id = n.end_user_id
  AND ms.end_user_id = n.end_user_id
  AND n.delete_at IS NULL
  AND e.delete_at IS NULL
  AND ms.delete_at IS NULL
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
      WHEN n:MemorySummary THEN {
        text: n.content,
        created_at: n.created_at,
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


# 查询与指定节点相连、且归属同一用户并有效关联到 MemorySummary/ExtractedEntity 的情绪记忆（Statement
# ）。
# 对应Memory_Space_Emotion_MemorySummary 查询语句
SUMMARY_EMOTIONS_QUERY = """
MATCH (n)-[]-(e)
WHERE elementId(n) = $id
  AND n.delete_at IS NULL
  AND e.delete_at IS NULL
  AND e.end_user_id = n.end_user_id
  AND EXISTS {
    MATCH (e)-[]-(ms)
    WHERE (ms:MemorySummary OR ms:ExtractedEntity)
      AND ms.delete_at IS NULL
      AND ms.end_user_id = n.end_user_id
  }
RETURN DISTINCT
  e.emotion_intensity AS emotion_intensity,
  e.created_at        AS created_at,
  e.emotion_type      AS emotion_type,
  e.statement         AS statement;
"""


# 查询指定用户全部未删除 MemorySummary 的概览，按创建时间倒序返回 id、标题、内容和创建时间。
EPISODIC_OVERVIEW_RECORDS_QUERY = """
        MATCH (s:MemorySummary)
        WHERE s.end_user_id = $end_user_id
          AND s.delete_at IS NULL
        RETURN elementId(s) AS id,
               s.name AS title,
               s.content AS content,
               s.created_at AS created_at
        ORDER BY s.created_at DESC
        """


# 统计指定用户未删除的 MemorySummary 总数。
EPISODIC_TOTAL_QUERY = """
        MATCH (s:MemorySummary)
        WHERE s.end_user_id = $end_user_id
          AND s.delete_at IS NULL
        RETURN count(s) AS total
        """


# 按 elementId 与用户查询单条未删除 MemorySummary 的详情（标题、内容、创建时间）。
EPISODIC_DETAIL_RECORD_QUERY = """
        MATCH (s:MemorySummary)
        WHERE elementId(s) = $memory_id AND s.end_user_id = $end_user_id
          AND s.delete_at IS NULL
        RETURN s.name AS title,
               s.content AS content,
               s.created_at AS created_at
        """


# 查询指定 MemorySummary 的最强情绪：沿 DERIVED_FROM_STATEMENT 找到来源 Statement，
# 筛选情绪类型和强度均非空的记录，按情绪强度倒序取第一条。
EPISODIC_EMOTION_QUERY = """
        MATCH (s:MemorySummary)
        WHERE elementId(s) = $summary_id AND s.end_user_id = $end_user_id
          AND s.delete_at IS NULL
        MATCH (s)-[:DERIVED_FROM_STATEMENT]->(stmt:Statement)
        WHERE stmt.emotion_type IS NOT NULL
          AND stmt.emotion_intensity IS NOT NULL
        RETURN stmt.emotion_type AS emotion_type,
               stmt.emotion_intensity AS emotion_intensity
        ORDER BY emotion_intensity DESC
        LIMIT 1
        """


# 用给定 WHERE 片段统计符合过滤条件的 MemorySummary 总数。
def build_episodic_filtered_count_query(where_str: str) -> str:
    return f"""
        MATCH (s:MemorySummary)
        WHERE {where_str}
        RETURN count(s) AS total
        """


# 用给定 WHERE 片段分页查询 MemorySummary，按创建时间倒序返回 id、标题、类型、内容与创建时间。
def build_episodic_page_query(where_str: str) -> str:
    return f"""
        MATCH (s:MemorySummary)
        WHERE {where_str}
        RETURN elementId(s) AS id,
            s.name AS title,
            s.memory_type AS memory_type,
            s.content AS content,
            s.created_at AS created_at
        ORDER BY s.created_at DESC
        SKIP $skip LIMIT $limit
        """


# 统计隐式画像来源摘要总数：UNION ALL 汇总内容非空的 SceneSummary（未过滤 delete_at）
# 与未删除的 MemorySummary 数量。
IMPLICIT_SUMMARY_COUNT_QUERY = """
            CALL {
                MATCH (scene:SceneSummary {end_user_id: $end_user_id})
                WHERE trim(coalesce(scene.content, '')) <> ''
                RETURN count(scene) AS summary_count
                UNION ALL
                MATCH (scene:MemorySummary {end_user_id: $end_user_id})
                WHERE scene.delete_at IS NULL
                  AND trim(coalesce(scene.content, '')) <> ''
                RETURN count(scene) AS summary_count
            }
            RETURN sum(summary_count) AS count
            """


# 按条件拼接隐式画像来源摘要列表查询：合并用户的 SceneSummary 与未删除 MemorySummary，过滤空内容，
# 可选按结束时间/创建时间区间（$start_date / $end_date）过滤，
# 按时间倒序分页返回 properties(scene) 及来源类型。
def build_implicit_summary_list_query(*, filter_start: bool, filter_end: bool) -> str:
    # 基础部分：用 UNION ALL 合并两类摘要节点（SceneSummary 未过滤 delete_at，
    # MemorySummary 需未删除），并排除内容为空的记录
    query = """
        CALL {
            MATCH (scene:SceneSummary {end_user_id: $end_user_id})
            RETURN scene
            UNION ALL
            MATCH (scene:MemorySummary {end_user_id: $end_user_id})
            WHERE scene.delete_at IS NULL
            RETURN scene
        }
        WITH scene
        WHERE trim(coalesce(scene.content, '')) <> ''
        """
    # 可选时间过滤：优先取 ended_at，缺失时回落到 created_at
    if filter_start:
        query += " AND coalesce(scene.ended_at, scene.created_at) >= $start_date"
    if filter_end:
        query += " AND coalesce(scene.ended_at, scene.created_at) <= $end_date"
    # 返回完整属性与来源类型标识（scene_summary / memory_summary），按时间倒序、id 升序分页
    query += """
        RETURN properties(scene) AS scene,
               CASE WHEN scene:SceneSummary THEN 'scene_summary'
                    ELSE 'memory_summary' END AS summary_type
        ORDER BY coalesce(scene.ended_at, scene.created_at) DESC, scene.id ASC
        LIMIT $limit
        """
    return query


# The portal uses MemorySummary element IDs, not SceneCommunity business IDs.
# Only pass native temporal values to datetime(). The repository parses legacy
# strings individually because one invalid date would abort the whole query.
_SUMMARY_CREATED_AT = """
CASE WHEN s.created_at IS NULL THEN null
     WHEN s.created_at IS :: LOCAL DATETIME | ZONED DATETIME
       THEN datetime({datetime: s.created_at, timezone: 'UTC'}).epochMillis
     ELSE coalesce(toIntegerOrNull(toStringOrNull(s.created_at)), toStringOrNull(s.created_at))
END
"""

SUMMARY_OVERVIEW_QUERY = f"""
MATCH (s:MemorySummary {{end_user_id: $uid}})
WHERE s.delete_at IS NULL
WITH s, {_SUMMARY_CREATED_AT} AS created
RETURN count(s) AS total_all,
       collect(CASE WHEN ($since IS NULL OR created IS :: STRING NOT NULL OR created >= $since)
                     AND ($episodic_type = 'all' OR s.memory_type = $episodic_type)
                     AND ($keyword = '' OR toLower(s.name) CONTAINS toLower($keyword))
                THEN {{id: elementId(s), title: coalesce(nullIf(s.name, ''), '未命名'),
                      type: coalesce(s.memory_type, ''), created_at: created}}
               END) AS episodic_memories
"""

SUMMARY_DETAILS_QUERY = (
    """
MATCH (s:MemorySummary {end_user_id: $uid})
WHERE elementId(s) = $summary_id AND s.delete_at IS NULL
CALL (s) {
    MATCH (s)-[:DERIVED_FROM_STATEMENT]->(st:Statement {end_user_id: $uid})
    WHERE st.delete_at IS NULL AND st.statement <> ''
    WITH DISTINCT st ORDER BY st.created_at, elementId(st)
    RETURN collect(st.statement) AS content_records
}
CALL (s) {
    MATCH (s)-[:DERIVED_FROM_STATEMENT]->(st:Statement {end_user_id: $uid})
          -[:REFERENCES_ENTITY]->(e:ExtractedEntity {end_user_id: $uid})
    WHERE st.delete_at IS NULL AND e.delete_at IS NULL
      AND e.name <> '' AND e.activation_value IS NOT NULL
    WITH e.name AS name, max(e.activation_value) AS score
    ORDER BY score DESC, name LIMIT 3
    RETURN collect(name) AS involved_objects
}
CALL (s) {
    MATCH (s)-[:DERIVED_FROM_STATEMENT]->(st:Statement {end_user_id: $uid})
    WHERE st.delete_at IS NULL AND st.emotion_type <> '' AND st.emotion_intensity IS NOT NULL
    WITH st ORDER BY st.emotion_intensity DESC, elementId(st) LIMIT 1
    RETURN head(collect(st.emotion_type)) AS emotion
}
"""
    f"""RETURN elementId(s) AS id, coalesce(s.memory_type, '') AS episodic_type,
       {_SUMMARY_CREATED_AT} AS created_at,
       involved_objects, content_records, emotion
"""
)
