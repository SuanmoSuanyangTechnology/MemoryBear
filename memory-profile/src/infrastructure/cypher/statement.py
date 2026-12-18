"""Queries centered on memory statements."""

import re

from src.emotion.emotion_buckets import LEGACY_EMOTION_MAP


# 构建情绪标签统计查询：统计指定用户未删除且 emotion_type 非空的 Statement；
# 可选按情绪类型集合（$emotion_types）及创建时间闭区间（$start/$end）过滤，
# 按情绪类型分组返回条数、情绪强度之和与有效强度条数。
def build_emotion_tags_query(*, filter_emotion: bool, filter_start: bool, filter_end: bool) -> str:
    clauses = [
        "s.end_user_id = $end_user_id",
        "s.delete_at IS NULL",
        "s.emotion_type IS NOT NULL",
    ]
    if filter_emotion:
        clauses.append("s.emotion_type IN $emotion_types")
    if filter_start:
        clauses.append("s.created_at IS NOT NULL AND datetime(s.created_at) >= datetime($start)")
    if filter_end:
        clauses.append("s.created_at IS NOT NULL AND datetime(s.created_at) <= datetime($end)")
    return f"""
        MATCH (s:Statement)
        WHERE {" AND ".join(clauses)}
        RETURN s.emotion_type AS emotion_type, count(*) AS count,
               sum(s.emotion_intensity) AS intensity_sum,
               count(s.emotion_intensity) AS intensity_count
        """


# Keep type validation before temporal comparisons: legacy strings are not dates.
_ELIGIBLE_STATEMENTS = """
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


# 短期记忆语句总数：复用 _ELIGIBLE_STATEMENTS 的筛选条件，按去重后的语句 id 计数。
SHORT_TERM_COUNT_QUERY = (
    _ELIGIBLE_STATEMENTS
    + """
RETURN count(DISTINCT s.id) AS total
"""
)


# 按情绪类型集合统计指定用户未删除的情绪记忆（Statement）数量，
# emotion_type 比较前转小写并去除首尾空白。
EMOTIONAL_MEMORY_COUNT_QUERY = """MATCH (n:Statement)
            WHERE n.end_user_id=$end_user_id AND n.delete_at IS NULL
              AND n.emotion_type IS NOT NULL
              AND toLower(trim(n.emotion_type)) IN $emotion_types
            RETURN count(n) AS count"""


# 短期记忆语句列表：复用 _ELIGIBLE_STATEMENTS 的筛选条件，返回语句 id、文本及归一化后的起止时间、
# 提及时间和时间未指明标记。
SHORT_TERM_MEMOS_QUERY = (
    _ELIGIBLE_STATEMENTS
    + """
RETURN s.id AS id, s.statement AS statement,
       start_at, end_at, mentioned_at, is_time_unspecified
"""
)


# 兴趣实体证据语句：按 $entity_ids 顺序为每个实体收集最多 $per_entity_limit 条有效 Statement，
# 合并去重后按首次命中的实体顺序排序，返回截断后的语句文本及其关联命中的实体 id 列表。
INTEREST_STATEMENT_EVIDENCE = """
UNWIND range(0, size($entity_ids) - 1) AS entity_rank
WITH entity_rank, $entity_ids[entity_rank] AS entity_id
MATCH (s:Statement)-[:REFERENCES_ENTITY]->(e:ExtractedEntity {id: entity_id})
WHERE s.end_user_id = $id
  AND e.end_user_id = $id
  AND s.delete_at IS NULL
  AND e.delete_at IS NULL
  AND s.id IS NOT NULL
  AND s.statement IS NOT NULL
  AND trim(toString(s.statement)) <> ''
  AND (
    s.speaker IS NULL
    OR toLower(trim(toString(s.speaker))) = 'user'
  )
WITH entity_rank, entity_id, s
ORDER BY entity_rank ASC,
         CASE WHEN toLower(trim(toString(s.speaker))) = 'user' THEN 0 ELSE 1 END ASC,
         coalesce(s.dialog_at, s.created_at) DESC,
         s.id ASC
WITH entity_rank, entity_id, collect(s)[0..$per_entity_limit] AS statements
UNWIND statements AS s
WITH s, min(entity_rank) AS first_entity_rank
MATCH (s)-[:REFERENCES_ENTITY]->(related_entity:ExtractedEntity)
WHERE related_entity.id IN $entity_ids
  AND related_entity.end_user_id = $id
  AND related_entity.delete_at IS NULL
WITH s,
     first_entity_rank,
     collect(DISTINCT toString(related_entity.id)) AS related_entity_ids
RETURN toString(s.id) AS statement_id,
       [entity_id IN $entity_ids WHERE entity_id IN related_entity_ids] AS entity_ids,
       substring(trim(toString(s.statement)), 0, $max_chars) AS statement_text
ORDER BY first_entity_rank ASC,
         CASE WHEN toLower(trim(toString(s.speaker))) = 'user' THEN 0 ELSE 1 END ASC,
         coalesce(s.dialog_at, s.created_at) DESC,
         statement_id ASC
LIMIT $limit
"""


# 查询指定用户最近的用户语句：过滤未删除、无未解决指代、指定 stmt_type 且文本非空，
# 按对话时间倒序取前 $limit 条。
RECENT_USER_STATEMENTS_QUERY = """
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


# 查询指定用户最近的 Statement 文本及创建时间，按创建时间倒序取前 $limit 条。
RECENT_STATEMENTS_QUERY = (
    "MATCH (s:Statement) "
    "WHERE s.end_user_id = $end_user_id AND s.statement IS NOT NULL "
    "RETURN s.statement AS statement, s.created_at AS created_at "
    "ORDER BY created_at DESC LIMIT $limit"
)

# PERMANENT_MEMORY_COUNT_QUERY(新) = _COUNT_PERMANENT（旧）
# 统计指定用户未删除的永久记忆（is_permanent = true）Statement 数量。
PERMANENT_MEMORY_COUNT_QUERY = """
MATCH (s:Statement {end_user_id: $end_user_id})
WHERE s.delete_at IS NULL AND coalesce(s.is_permanent, false) = true
RETURN count(s) AS used
"""

# LIVE_MEMORY_COUNT_QUERY(新) = _COUNT_LIVE（旧）
# 统计指定用户未删除（存活）的 Statement 总数。
LIVE_MEMORY_COUNT_QUERY = """
MATCH (s:Statement {end_user_id: $end_user_id})
WHERE s.delete_at IS NULL
RETURN count(s) AS total
"""

# PERMANENT_MEMORY_LIST_QUERY(新) = _LIST（旧）
# 查询指定用户的记忆价值排序列表并分页：g 为截断到 [0,1] 的 topology_score，
# t 为按创建时间计算的 30 天半衰期衰减系数；永久记忆 value_score 固定为 1.0，
# 否则为 0.75*g + 0.25*t。
# 按 value_score 倒序、created_at 倒序、id 升序分页，返回 sqrt(value_score)*100 作为 value_score。
PERMANENT_MEMORY_LIST_QUERY = """
MATCH (s:Statement {end_user_id: $end_user_id})
WHERE s.delete_at IS NULL
WITH s, elementId(s) AS id, toFloat(s.topology_score) AS raw_g,
     CASE
       WHEN s.created_at IS NULL THEN null
       ELSE datetime(s.created_at).epochMillis
     END AS created_epoch
WITH id, s, created_epoch,
     CASE
       WHEN raw_g IS NULL OR isNaN(raw_g) THEN 0.0
       WHEN raw_g < 0.0 THEN 0.0
       WHEN raw_g > 1.0 THEN 1.0
       ELSE raw_g
     END AS g
WITH id, s, g,
     CASE
       WHEN created_epoch IS NULL THEN 0.0
       WHEN created_epoch >= $evaluated_at_ms THEN 1.0
       ELSE 2.0 ^ (- ($evaluated_at_ms - created_epoch) / 2592000000.0)
     END AS t
WITH id, s,
     CASE WHEN coalesce(s.is_permanent, false) THEN 1.0
          ELSE 0.75 * g + 0.25 * t
     END AS value_score
ORDER BY value_score DESC, s.created_at DESC, id ASC
SKIP $skip
LIMIT $limit
RETURN id, 'Statement' AS label,
       {statement: s.statement, created_at: s.created_at,
        is_permanent: coalesce(s.is_permanent, false),
        value_score: sqrt(value_score) * 100} AS properties
"""


# 取消永久记忆标记：按 elementId 定位指定用户下未删除且业务 id 非空的 Statement，
# 将 is_permanent 置为 false 并返回业务 id。
UNMARK_PERMANENT_STATEMENT_QUERY = """
MATCH (s:Statement {end_user_id: $end_user_id})
WHERE elementId(s) = $element_id AND s.delete_at IS NULL
  AND s.id IS NOT NULL AND trim(toString(s.id)) <> ''
SET s.is_permanent = false
RETURN toString(s.id) AS node_id
"""


# 时间线记忆查询：以指定节点为锚点，汇总与之关联的三类记忆（情景记忆 / 长期沉淀 / 情绪记忆），
# 供“获取时间线记忆”接口按类型展示。参数 $id 为锚点节点的 elementId。
# 对应Memory_Timeline_Statement 查询语句
STATEMENT_TIMELINE_QUERY = """
// 1) 定位锚点节点：按 elementId 精确匹配，且未被软删除
MATCH (n)
WHERE elementId(n) = $id
  AND n.delete_at IS NULL

// 2) 子查询一：收集与锚点相连的“情景记忆”（ExtractedEntity 实体节点）
//    CALL (n) { ... } 为变量作用域子句，把外层变量 n 传入子查询
CALL (n) {
  WITH n
  // 任意类型、任意方向的关系；只要求另一端带 ExtractedEntity 标签
  MATCH (n)-[]-(m:ExtractedEntity)
  // 排除同时带 MemorySummary / Chunk 标签的混合节点，避免误归为情景记忆
  WHERE NOT m:MemorySummary AND NOT m:Chunk
    // 只保留同一用户的节点，保证数据归属隔离
    AND m.end_user_id = n.end_user_id
    AND m.delete_at IS NULL
  // 聚合为单个列表（无匹配时返回空列表），DISTINCT 对 map 结构去重
  RETURN collect(
    DISTINCT {
      text: m.name,
      created_at: m.created_at,
      type: "情景记忆"
    }
  ) AS ExtractedEntity
}

// 3) 子查询二：收集与锚点相连的“长期沉淀”（MemorySummary 节点）
CALL (n) {
  WITH n
  MATCH (n)-[]-(m:MemorySummary)
  // Chunk 是 MemorySummary 的子类型/附加标签，这里排除，只取摘要节点
  WHERE NOT m:Chunk
    AND m.end_user_id = n.end_user_id
    AND m.delete_at IS NULL
  RETURN collect(
    DISTINCT {
      text: m.content,
      created_at: m.created_at,
      type: "长期沉淀"
    }
  ) AS MemorySummary
}

// 4) 返回结果：两个集合 + 锚点节点自身作为“情绪记忆”的文本/时间/类型
//    两个 CALL 子查询各自恒定返回 1 行，因此外层始终只得到 1 条记录
RETURN
  ExtractedEntity,
  MemorySummary,
  {
    text: n.statement,
    created_at: n.created_at,
    type: "情绪记忆"
  } AS statement;
"""

# 查询指定节点id（Statement） 的情绪记忆（包含强度、类型、文本）。
# 对应Memory_Space_Emotion_Statement
STATEMENT_EMOTIONS_QUERY = """
MATCH (n)
WHERE elementId(n) = $id // 精确匹配节点 ID
  AND n.delete_at IS NULL
RETURN
  n.emotion_intensity AS emotion_intensity,
  n.created_at        AS created_at,
  n.emotion_type      AS emotion_type,
  n.statement         AS statement;
"""


_CYPHER_EXPR_RE = re.compile(r"^[a-z_]+\.[a-z_]+$")


def legacy_case_cypher(expr: str) -> str:
    """生成把旧值归一化为 10 类的 Cypher CASE 表达式。

    Args:
        expr: 属性表达式，必须形如 ``s.emotion_type``（只允许小写字母和下划线）。

    Returns:
        ``CASE expr WHEN 'fear' THEN 'anxiety' WHEN 'surprise' THEN 'neutral' ELSE expr END``

    Raises:
        ValueError: ``expr`` 不是合法的属性表达式（防止拼接注入，调用参数应全为代码常量）。
    """
    if not isinstance(expr, str) or not _CYPHER_EXPR_RE.match(expr):
        raise ValueError(f"invalid cypher property expression: {expr!r}")
    whens = " ".join(f"WHEN '{old}' THEN '{new}'" for old, new in LEGACY_EMOTION_MAP.items())
    return f"CASE {expr} {whens} ELSE {expr} END"

# 统计情绪关键词词云：将旧情绪类型归一化后，按关键词 + 情绪类型聚合出现频次和平均情绪强度。
EMOTION_WORDCLOUD_QUERY = f"""
        MATCH (s:Statement)
        WHERE s.end_user_id = $end_user_id
          AND s.delete_at IS NULL
          AND s.emotion_keywords IS NOT NULL AND s.emotion_type IS NOT NULL
          AND ($emotion_types IS NULL OR s.emotion_type IN $emotion_types)
        WITH s, {legacy_case_cypher("s.emotion_type")} AS emotion_type
        UNWIND s.emotion_keywords AS keyword
        WITH keyword, emotion_type, count(*) AS frequency,
             avg(s.emotion_intensity) AS avg_intensity
        WHERE keyword IS NOT NULL AND keyword <> ''
        RETURN keyword, frequency, emotion_type, avg_intensity
        ORDER BY frequency DESC LIMIT $limit
        """


# 查询指定起始时间（>= $start）之后的情绪记忆语句，按创建时间升序返回。
EMOTIONS_IN_RANGE_QUERY = """
            MATCH (s:Statement)
            WHERE s.end_user_id = $end_user_id AND s.delete_at IS NULL
              AND s.emotion_type IS NOT NULL AND s.created_at IS NOT NULL
              AND datetime(s.created_at) >= datetime($start)
            RETURN s.id AS statement_id, s.emotion_type AS emotion_type,
                   s.emotion_intensity AS emotion_intensity, s.created_at AS created_at
            ORDER BY datetime(s.created_at) ASC
            """
