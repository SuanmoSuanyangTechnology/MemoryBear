"""Queries for graph topology and cross-node statistics and operations."""

from src.common.vocabulary import NODE_PROPERTY_WHITELIST, WHITELIST_DEFAULT_FIELDS


# 由repositories/graph.py 迁移过来的函数
def whitelist_projection(label: str) -> str:
    """构建单 label 的白名单 Cypher map projection。

    ``properties(n)`` 会把节点上的**全部**属性序列化回传，其中包含
    ``statement_embedding`` / ``chunk_embedding`` / ``name_embedding`` 等
    1024 维向量；而 service 层的 ``_properties()`` 只保留白名单字段，向量随即
    被丢弃。因此把投影下推到 Cypher，只回传真正会进入响应的字段。

    字段名取自 :data:`NODE_PROPERTY_WHITELIST`（代码内常量，非请求入参），
    不存在注入风险。
    """

    fields = NODE_PROPERTY_WHITELIST.get(label, WHITELIST_DEFAULT_FIELDS)
    return ", ".join(f"{field}: n.{field}" for field in fields)

# 由repositories/graph.py 迁移过来的函数
def variable_projection(alias: str, fields: tuple[str, ...]) -> str:
    """构建「某个 Cypher 变量上指定字段」的 map projection。

    与 :func:`whitelist_projection` 的区别：后者按 label 从
    :data:`NODE_PROPERTY_WHITELIST` 取字段，这里由调用方直接给出字段元组 ——
    社区图谱的字段来自 :data:`COMMUNITY_GRAPH_*_FIELDS`，与其 Python 侧过滤
    同源，避免「查什么」和「取什么」两份清单各自漂移。

    字段名全部是代码内常量，非请求入参，不存在注入风险。
    """

    return "{" + ", ".join(f"{field}: {alias}.{field}" for field in fields) + "}"


# Center_Mode 单次查询会返回混合 label 的邻居，按 ``labels(n)[0]`` 分派到各自的白名单
# （api ``build_center_node_neighbors_query`` 同款）。原先取全部白名单字段的并集，每个
# 邻居都要读 30 个属性、回传 30 个键（其中大部分是 null），实测同一请求 DB accesses
# 8161 → 4557、载荷 27.5 KB → 11.6 KB。未登记的 label 回落到只有 caption。
_CENTER_PROPERTY_CASE = (
    "CASE labels(n)[0]\n"
    + "\n".join(
        f"                    WHEN '{label}' THEN {variable_projection('n', fields)}"
        for label, fields in sorted(NODE_PROPERTY_WHITELIST.items())
    )
    + f"\n                    ELSE {variable_projection('n', WHITELIST_DEFAULT_FIELDS)} END"
)


# 工作空间统计的 ES 缺失用户回退计数（api
# ``WorkspaceStatisticsStorage.get_statistics`` 同款 Cypher）。
# 按 $end_user_ids 批量汇总：未删除且 is_explicit_memory 的 ExtractedEntity 总数，
# 以及未删除且有 emotion_type 的 Statement 总数。
WORKSPACE_FALLBACK_STATISTICS_QUERY = """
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


# 单用户的三类图计数合并为一条查询：一次会话、一次往返，三个数字来自同一快照。
# 各子查询保留与单指标查询逐字一致的 label + end_user_id 谓词，索引计划不变。
# 三类计数分别为：未删除 MemorySummary 数（episodic_count）、
# 未删除显式语义记忆 ExtractedEntity 数（explicit_entity_count）、
# 未删除且 emotion_type（转小写去空白后）属于 $emotion_types 的 Statement 数（emotional_count）。
GRAPH_MEMORY_COUNTS_QUERY = """
UNWIND [$end_user_id] AS uid
CALL (uid) {
    MATCH (summary:MemorySummary)
    WHERE summary.end_user_id = uid
      AND summary.delete_at IS NULL
    RETURN count(summary) AS episodic_count
}
CALL (uid) {
    MATCH (entity:ExtractedEntity)
    WHERE entity.end_user_id = uid
      AND entity.delete_at IS NULL
      AND entity.is_explicit_memory = true
    RETURN count(entity) AS explicit_entity_count
}
CALL (uid) {
    MATCH (statement:Statement)
    WHERE statement.end_user_id = uid
      AND statement.delete_at IS NULL
      AND statement.emotion_type IS NOT NULL
      AND toLower(trim(statement.emotion_type)) IN $emotion_types
    RETURN count(statement) AS emotional_count
}
RETURN episodic_count, explicit_entity_count, emotional_count
"""


# 显式记忆图谱：按 $end_user_ids 批量查询每个用户的“用户”实体节点（未删除，按 entity_type/名称匹配）
# 、
# 这些用户实体经两跳关系关联的未删除 MemorySummary 摘要、事件时间线，
# 以及 is_explicit_memory 语义记忆数量（未删除）。
EXPLICIT_MEMORY_GRAPH_QUERY = """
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


# 查询指定 label 的节点列表（按 elementId 排序取前 $limit 个），返回节点 id、label、
# 白名单属性投影及该用户视角下的关系数量。
def build_nodes_by_type_query(node_type: str) -> str:
    # 先按 elementId 截断，再展开关系，避免为未返回的节点统计度数。
    return f"""
            MATCH (n:`{node_type}`)
            WHERE n.end_user_id = $end_user_id AND n.delete_at IS NULL
            WITH n ORDER BY elementId(n) LIMIT $limit
            OPTIONAL MATCH (n)-[rel]-(other)
            WHERE other.end_user_id = $end_user_id
              AND rel.delete_at IS NULL AND other.delete_at IS NULL
            RETURN elementId(n) AS id, labels(n)[0] AS label,
                   {{{whitelist_projection(node_type)}}} AS properties,
                   count(rel) AS rel_count
        """


# 以 $center_node_id 为中心向外扩展最多 depth 跳，收集与中心节点连通的节点（按 $limit 截断），
# 返回节点 id、label、按 label 分派的属性投影及该用户视角下的关系数量。
def build_centered_nodes_query(depth: int) -> str:
    # 路径必须完整属于该用户。强制 MATCH 保留无可用邻居时返回空列表的语义。
    return f"""
            MATCH path=(center)-[*1..{depth}]-(connected)
            WHERE center.end_user_id = $end_user_id
              AND elementId(center) = $center_node_id
              AND all(node IN nodes(path) WHERE node.end_user_id = $end_user_id
                                            AND node.delete_at IS NULL)
              AND all(edge IN relationships(path) WHERE edge.delete_at IS NULL)
            WITH collect(DISTINCT center) + collect(DISTINCT connected) AS all_nodes
            UNWIND all_nodes AS n
            WITH DISTINCT n LIMIT $limit
            OPTIONAL MATCH (n)-[rel]-(other)
            WHERE other.end_user_id = $end_user_id
              AND rel.delete_at IS NULL AND other.delete_at IS NULL
            RETURN elementId(n) AS id, labels(n)[0] AS label,
                   {_CENTER_PROPERTY_CASE} AS properties,
                   count(rel) AS rel_count
        """


# 按 label 统计指定用户未删除的节点数量。
def build_graph_count_by_type_query(node_type: str) -> str:
    return f"""MATCH (n:`{node_type}`)
            WHERE n.end_user_id = $end_user_id AND n.delete_at IS NULL
            RETURN count(n) AS count"""


# 查询 $node_ids 内部、属于指定用户且两端节点和关系均未删除的有向边，
# 返回边 id、类型、起点/终点及关系属性投影。
GRAPH_EDGES_QUERY = """
            MATCH (a)-[r]->(b)
            WHERE elementId(a) IN $node_ids AND elementId(b) IN $node_ids
              AND a.end_user_id = $end_user_id AND b.end_user_id = $end_user_id
              AND a.delete_at IS NULL AND b.delete_at IS NULL AND r.delete_at IS NULL
            RETURN elementId(r) AS id, type(r) AS type,
                   elementId(a) AS source, elementId(b) AS target,
                   {
                       caption: r.caption,
                       created_at: r.created_at,
                       valid_at: r.valid_at,
                       predicate: r.predicate,
                       predicate_surface: r.predicate_surface,
                       predicate_description: r.predicate_description
                   } AS properties
            """

# 按用户批量统计未删除的 Statement / Chunk / ExtractedEntity 节点数量（不含 Preference）
DASHBOARD_ACTIVE_COUNTS_QUERY = """MATCH (n) WHERE n.end_user_id IN $ids AND n.delete_at IS NULL
            AND (n:Statement OR n:Chunk OR n:ExtractedEntity)
            RETURN n.end_user_id AS uid, count(n) AS count"""


# 批量统计多个用户各自的未删除节点总数（不限制 label），按 end_user_id 排序返回。
SEARCH_FOR_ALL_BATCH = """
    MATCH (n) WHERE n.end_user_id IN $end_user_ids AND n.delete_at is NULL
    RETURN
        n.end_user_id as user_id,
        count(n) as total
    ORDER BY user_id
    """


# 统计单个用户未删除的 Statement / Chunk / ExtractedEntity 节点数量。
FORGET_COUNT_ACTIVE_NODES = """
    MATCH (n {end_user_id: $end_user_id})
    WHERE n.delete_at IS NULL
      AND (n:Statement OR n:Chunk OR n:ExtractedEntity)
    RETURN count(n) AS cnt
"""


# 查询指定用户下名为“用户”的实体节点：由同用户未删除节点 n 出发，
# 经有向关系指向同用户未删除的 m（name="用户"），
# 返回去重后的 m 的 elementId（用于后续交互频率统计）。
# 对应Memory_Space_User 查询语句
INTERACTION_USER_QUERY = """
MATCH (n)-[r]->(m)
WHERE n.end_user_id = $end_user_id AND m.name = "用户"
  AND m.end_user_id = $end_user_id
  AND n.delete_at IS NULL
  AND m.delete_at IS NULL
return DISTINCT elementId(m) as id
"""


# 查询“用户”实体与目标节点之间的关联语句：沿两跳无向关系 (u)-[]-(x)-[]-(h)，
# 在 $user_id 与 $id 节点均同属一个用户且三段节点均未删除的前提下，
# 返回去重后的中间节点 x 的 statement 与 created_at。
# 对应Memory_Space_Associative 查询语句
INTERACTION_ASSOCIATIVE_QUERY = """
MATCH (u)-[]-(x)-[]-(h)
WHERE elementId(u) = $user_id
  AND elementId(h) = $id
  AND u.end_user_id = h.end_user_id
  AND x.end_user_id = h.end_user_id
  AND u.delete_at IS NULL
  AND x.delete_at IS NULL
  AND h.delete_at IS NULL
RETURN DISTINCT
 x.statement as statement,x.created_at as created_at
"""


# 按 elementId 查询未删除节点的归属用户 end_user_id。
MEMORY_NODE_OWNER_QUERY = (
    "MATCH (n) WHERE elementId(n) = $id AND n.delete_at IS NULL RETURN n.end_user_id AS end_user_id"
)


# 查询手动删除的目标节点：校验归属 $owner 且 label 在 $labels 内，返回业务 id、
# labels 及各类型节点的展示文本字段。
MANUAL_DELETE_TARGET_QUERY = (
    "MATCH (n) WHERE elementId(n) = $id AND n.end_user_id = $owner "
    "AND any(label IN labels(n) WHERE label IN $labels) "
    "RETURN n.id AS node_id, labels(n) AS labels, "
    "n.content AS content, n.statement AS statement, n.text AS text, "
    "n.name AS name, n.preference_text_all AS preference_text_all"
)

# 按「标签 + 业务 ID + 所属用户」精确定位一个节点，连同其所有关系一起删除，并返回被删节点的业务 ID
def build_manual_delete_query(label: str) -> str:
    return (
        f"MATCH (n:`{label}`) WHERE n.id = $node_id AND n.end_user_id = $owner "
        "WITH n, n.id AS node_id DETACH DELETE n RETURN node_id"
    )

# 统计单个用户的全部未删除节点数量（不限制 label）
COUNT_END_USER_NODES = """
MATCH (n) WHERE n.end_user_id = $end_user_id AND n.delete_at is NULL
RETURN count(n) AS total
"""
