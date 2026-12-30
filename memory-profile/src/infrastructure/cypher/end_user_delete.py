"""Queries for deleting an end user's memory graph."""

# 按 elementId 排序分批删除指定用户的节点（每批 $batch_size），并在删除前计算可投影身份：
# 仅当节点恰好命中一个受支持 label 且业务 id 非空时返回 node_id/label 且 projectable 为 true，
# 否则为 null/false。
END_USER_DELETE_BATCH_WITH_IDENTITIES = """
MATCH (n {end_user_id: $end_user_id})
WITH n, [
    label IN $supported_labels
    WHERE label IN labels(n)
] AS memory_labels,
     elementId(n) AS element_id
ORDER BY element_id
LIMIT $batch_size
WITH n,
     element_id,
     CASE
         WHEN size(memory_labels) = 1
              AND n.id IS NOT NULL
              AND trim(toString(n.id)) <> ''
         THEN toString(n.id)
         ELSE null
     END AS node_id,
     CASE
         WHEN size(memory_labels) = 1
              AND n.id IS NOT NULL
              AND trim(toString(n.id)) <> ''
         THEN head(memory_labels)
         ELSE null
     END AS label,
     size(memory_labels) = 1
         AND n.id IS NOT NULL
         AND trim(toString(n.id)) <> '' AS projectable
DETACH DELETE n
RETURN element_id, node_id, label, projectable
ORDER BY element_id
"""


# 统计指定用户剩余的节点数量，用于判断分批删除是否完成。
END_USER_DELETE_REMAINING_COUNT = """
MATCH (n {end_user_id: $end_user_id})
RETURN count(n) AS remaining_nodes
"""


# 删除所有 r.end_user_id 为指定用户的残留关系，返回删除的关系数量。
DELETE_END_USER_DANGLING_RELATIONSHIPS = """
MATCH ()-[r]->()
WHERE r.end_user_id = $end_user_id
DELETE r
RETURN count(r) AS deleted_relationships
"""
