"""Queries for scene summaries, communities, and their graphs."""

from src.common.vocabulary import COMMUNITY_GRAPH_ENTITY_FIELDS, COMMUNITY_GRAPH_NODE_FIELDS
from src.infrastructure.cypher.graph import variable_projection
from src.schemas.scene_community_graph import COMMUNITY_FIELDS, SCENE_FIELDS

# 由repositories/graph.py 迁移过来的函数
# 社区图谱（``community_graph_rows``）的三个投影：与 service 侧的
# ``COMMUNITY_GRAPH_*_FIELDS`` 同源，且在此一次性构建，不在每请求里重建。
_COMMUNITY_NODE_PROJECTION = variable_projection("c", COMMUNITY_GRAPH_NODE_FIELDS)


_COMMUNITY_ENTITY_PROJECTION = variable_projection("e", COMMUNITY_GRAPH_ENTITY_FIELDS)


_COMMUNITY_NEIGHBOR_PROJECTION = variable_projection("e2", COMMUNITY_GRAPH_ENTITY_FIELDS)


# 批量统计给定用户 id 集合下未删除的 SceneCommunity 总数。
SCENE_COMMUNITY_COUNT_QUERY = """
MATCH (c:SceneCommunity)
WHERE c.end_user_id IN $ids AND c.delete_at IS NULL
RETURN count(c) AS total
"""


# 社区图谱行查询：从用户的 Community 出发，经 BELONGS_TO_COMMUNITY 找到归属实体，再可选匹配实体间的
# EXTRACTED_RELATIONSHIP 邻居（邻居需未删除），返回社区、实体、归属边、邻居和关系投影，
# 并带方向标记 r_from_e。
COMMUNITY_GRAPH_ROWS_QUERY = f"""
            MATCH (c:Community {{end_user_id: $end_user_id}})
            MATCH (e:ExtractedEntity {{end_user_id: $end_user_id}})
                  -[b:BELONGS_TO_COMMUNITY]->(c)
            WHERE e.delete_at IS NULL
            OPTIONAL MATCH (e)-[r:EXTRACTED_RELATIONSHIP]-
                           (e2:ExtractedEntity {{end_user_id: $end_user_id}})
            WHERE e2.delete_at IS NULL
            RETURN elementId(c) AS c_id, {_COMMUNITY_NODE_PROJECTION} AS c_props,
                   elementId(e) AS e_id, {_COMMUNITY_ENTITY_PROJECTION} AS e_props,
                   elementId(b) AS b_id, elementId(e2) AS e2_id,
                   {_COMMUNITY_NEIGHBOR_PROJECTION} AS e2_props, elementId(r) AS r_id,
                   properties(r) AS r_props, startNode(r) = e AS r_from_e
            """


# 社区图谱节点查询：返回指定用户的 Community 节点及通过 BELONGS_TO_COMMUNITY 归属它们的未删除 Extrac
# tedEntity，
# 输出两端 elementId 与完整 properties。
COMMUNITY_GRAPH_NODES_QUERY = """
            MATCH (e:ExtractedEntity)-[:BELONGS_TO_COMMUNITY]->(c:Community)
            WHERE c.end_user_id = $end_user_id AND e.end_user_id = $end_user_id
              AND e.delete_at IS NULL
            RETURN elementId(c) AS c_id, properties(c) AS c_props,
                   elementId(e) AS e_id, properties(e) AS e_props
            """


# 社区图谱边查询：返回指定用户的社区归属边（ExtractedEntity -> Community 的 BELONGS_TO_COMMUNITY）
# 及实体间关系边（ExtractedEntity -> ExtractedEntity 的 EXTRACTED_RELATIONSHIP），
# 要求相关节点未删除，
# 输出边 id/type/端点及 properties。
COMMUNITY_GRAPH_EDGES_QUERY = """
            MATCH (a)-[r]->(b)
            WHERE a.end_user_id = $end_user_id AND b.end_user_id = $end_user_id
              AND ((a:ExtractedEntity AND b:Community AND type(r) = 'BELONGS_TO_COMMUNITY'
                    AND a.delete_at IS NULL)
                OR (a:ExtractedEntity AND b:ExtractedEntity
                    AND type(r) = 'EXTRACTED_RELATIONSHIP'
                    AND a.delete_at IS NULL AND b.delete_at IS NULL))
            RETURN elementId(r) AS id, type(r) AS type, elementId(a) AS source,
                   elementId(b) AS target, properties(r) AS properties
            """


# 构建探测查询：按 end_user_id 匹配指定 label 的节点，返回业务 id 与指定字段投影，
# 最多 $probe_limit 条。
def _query(label: str, variable: str, fields: tuple[str, ...]) -> str:
    # label/fields only come from constants, never from a request parameter.
    projection = ", ".join(f".{field}" for field in fields)
    return (
        f"MATCH ({variable}:{label} {{end_user_id: $end_user_id}}) "
        f"RETURN {variable}.id AS id, {variable} {{{projection}}} AS properties "
        "LIMIT $probe_limit"
    )


# 社区节点探测查询：以 SceneCommunity 节点和 COMMUNITY_FIELDS 投影生成。
COMMUNITIES_QUERY = _query("SceneCommunity", "c", COMMUNITY_FIELDS)


# 场景摘要探测查询：以 SceneSummary 节点和 SCENE_FIELDS 投影生成。
SCENES_QUERY = _query("SceneSummary", "s", SCENE_FIELDS)


# 场景社区概览：查询用户的未删除 SceneCommunity，支持按分类、关键词（含关联 SceneSummary 内容）
# 过滤，
# 按场景数/更新时间/创建时间排序，并返回总数、过滤后总数及分页结果（scene_count 取 member_count）。
COMMUNITY_OVERVIEW_QUERY = """
MATCH (c:SceneCommunity {end_user_id: $uid})
WHERE c.delete_at IS NULL
WITH collect(c) AS communities
CALL {
    WITH communities
    UNWIND communities AS c
    WITH c
    WHERE ($category IS NULL OR c.category_l1 = $category)
      AND ($keyword = ''
           OR toLower(coalesce(c.topic_name, '')) CONTAINS $keyword
           OR toLower(coalesce(c.topic_scope, '')) CONTAINS $keyword
           OR toLower(coalesce(c.summary, '')) CONTAINS $keyword
           OR EXISTS {
               MATCH (s:SceneSummary {end_user_id: $uid})
               WHERE s.scene_community_id = c.id AND s.delete_at IS NULL
                 AND toLower(coalesce(s.content, '')) CONTAINS $keyword
           })
    WITH c, coalesce(c.member_count, 0) AS scene_count
    ORDER BY
        CASE WHEN $sort = 'scene_count_desc' THEN scene_count END DESC,
        CASE WHEN $sort IN ['scene_count_desc', 'updated_at_desc']
             THEN c.updated_at IS NULL END ASC,
        CASE WHEN $sort IN ['scene_count_desc', 'updated_at_desc'] THEN c.updated_at END DESC,
        CASE WHEN $sort = 'created_at_desc' THEN c.created_at IS NULL END ASC,
        CASE WHEN $sort = 'created_at_desc' THEN c.created_at END DESC,
        c.id ASC
    RETURN collect({community: properties(c), scene_count: scene_count}) AS matched
}
RETURN size(communities) AS total, size(matched) AS filtered_total,
       matched[$skip..($skip + $limit)] AS items
"""


# 场景社区详情：按用户和社区 id 查询未删除的 SceneCommunity，
# 同时统计其未删除 SceneSummary 数量，并按场景时间倒序（时间为空排最后）分页返回场景列表。
COMMUNITY_DETAILS_QUERY = """
MATCH (c:SceneCommunity {end_user_id: $uid, id: $id})
WHERE c.delete_at IS NULL
CALL {
    WITH c
    MATCH (s:SceneSummary {end_user_id: $uid})
    WHERE s.scene_community_id = c.id AND s.delete_at IS NULL
    RETURN count(s) AS scene_count
}
CALL {
    WITH c
    MATCH (s:SceneSummary {end_user_id: $uid})
    WHERE s.scene_community_id = c.id AND s.delete_at IS NULL
    WITH s, coalesce(s.ended_at, s.started_at, s.created_at) AS scene_time
    ORDER BY scene_time IS NULL ASC, scene_time DESC, s.id ASC
    SKIP $skip LIMIT $limit
    RETURN collect(properties(s)) AS items
}
RETURN properties(c) AS community, items, scene_count
"""
