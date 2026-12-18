"""Queries for merging end-user memory graphs."""

from src.services.metadata_merge import LEGACY_METADATA_FIELDS

# 删除源用户的偏好节点
END_USER_MERGE_DELETE_SOURCE_PREFERENCE = """
MATCH (n:Preference)
WHERE elementId(n) = $element_id
  AND n.end_user_id = $source_id
DETACH DELETE n
RETURN $element_id AS element_id
"""

# 删除源用户的用户实体节点（ExtractedEntity）
END_USER_MERGE_DELETE_SOURCE_USER = """
MATCH (n:ExtractedEntity)
WHERE elementId(n) = $element_id
  AND n.end_user_id = $source_id
WITH n, elementId(n) AS element_id, toString(n.id) AS node_id
DETACH DELETE n
RETURN element_id, node_id, 'ExtractedEntity' AS label
"""

# 查询用户所有偏好节点
END_USER_MERGE_PREFERENCE_SNAPSHOT = """
MATCH (n:Preference {end_user_id: $end_user_id})
RETURN elementId(n) AS element_id,
       properties(n) AS properties
ORDER BY n.domain, n.subject, n.situation_key, element_id
"""

# 重新分配源用户剩余节点到目标用户
END_USER_MERGE_REASSIGN_NODES_WITH_IDENTITIES = """
MATCH (n {end_user_id: $source_id})
WITH n,
     elementId(n) AS element_id,
     toString(n.id) AS node_id,
     head([
         label IN $supported_labels
         WHERE label IN labels(n)
     ]) AS label
SET n.end_user_id = $target_id
RETURN element_id, node_id, label
ORDER BY element_id
"""

# 重新分配偏好节点
END_USER_MERGE_REASSIGN_PREFERENCE = """
MATCH (n:Preference)
WHERE elementId(n) = $element_id
  AND n.end_user_id = $source_id
SET n.end_user_id = $target_id,
    n.updated_at = $updated_at
RETURN elementId(n) AS element_id
"""

# 重新分配源用户的所有关系
END_USER_MERGE_REASSIGN_RELATIONSHIPS = """
MATCH ()-[r]->()
WHERE r.end_user_id = $source_id
SET r.end_user_id = $target_id
RETURN count(r) AS updated_edges
"""

# 重定向入边关系
END_USER_MERGE_REDIRECT_INCOMING = """
MATCH (src:ExtractedEntity)
WHERE elementId(src) = $source_element_id
MATCH (tgt:ExtractedEntity)
WHERE elementId(tgt) = $target_element_id
WITH src, tgt
MATCH (src)<-[r_in]-(other)
WHERE NOT (other:ExtractedEntity)
WITH other, tgt, r_in
CALL apoc.create.relationship(other, type(r_in), properties(r_in), tgt)
YIELD rel AS r_new
SET r_new.end_user_id = $target_id
DELETE r_in
RETURN count(r_new) AS redirected
"""

# 重定向出边关系
END_USER_MERGE_REDIRECT_OUTGOING = """
MATCH (src:ExtractedEntity)
WHERE elementId(src) = $source_element_id
MATCH (tgt:ExtractedEntity)
WHERE elementId(tgt) = $target_element_id
WITH src, tgt
MATCH (src)-[r_out]->(other)
WHERE NOT (other:ExtractedEntity)
WITH other, tgt, r_out
CALL apoc.create.relationship(tgt, type(r_out), properties(r_out), other)
YIELD rel AS r_new
SET r_new.end_user_id = $target_id
DELETE r_out
RETURN count(r_new) AS redirected
"""

# 查询源用户所有记忆节点（不包括偏好）
END_USER_MERGE_SOURCE_SNAPSHOT = """
MATCH (n {end_user_id: $source_id})
WHERE NOT n:Preference
RETURN elementId(n) AS element_id,
       toString(n.id) AS node_id,
       [label IN $supported_labels WHERE label IN labels(n)] AS memory_labels,
       properties(n) AS properties
ORDER BY element_id
"""

# 查询目标用户的用户实体节点（name='用户' 的 ExtractedEntity）
END_USER_MERGE_TARGET_USER_SNAPSHOT = """
MATCH (n:ExtractedEntity {end_user_id: $target_id})
WHERE n.name = '用户'
RETURN elementId(n) AS element_id,
       toString(n.id) AS node_id,
       [label IN $supported_labels WHERE label IN labels(n)] AS memory_labels,
       properties(n) AS properties
ORDER BY element_id
"""

# 更新目标用户节点属性
END_USER_MERGE_UPDATE_TARGET_USER = """
MATCH (n:ExtractedEntity)
WHERE elementId(n) = $element_id
  AND n.end_user_id = $target_id
SET n += $merged_properties
RETURN elementId(n) AS element_id,
       toString(n.id) AS node_id,
       'ExtractedEntity' AS label
"""


# TODO: 迁移遗留的未被引用代码，待确认后删除。旧 API 仅在实体去重合并（keeper/loser）
# 的 Cypher 中拼接此片段，
# memory-profile 未迁移该实体合并查询；用户归并的旧字段合并已改由 merge_legacy_user_properties 在 Py
# thon 计算后
# 通过 END_USER_MERGE_UPDATE_TARGET_USER 的 SET n += $merged_properties 写回。
# 若后续迁入实体去重合并查询再复用，
# 否则确认后与本文件顶部 LEGACY_METADATA_FIELDS 导入一并清理。
#: 将实体的旧版字段合并进保留节点的 Cypher 片段。
LEGACY_METADATA_MERGE_CLAUSES = "\n".join(
    f"""
WITH keeper, loser,
     CASE WHEN keeper.{field} IS NULL THEN []
          WHEN keeper.{field} IS :: LIST<ANY> THEN keeper.{field}
          ELSE [keeper.{field}] END
     + CASE WHEN loser.{field} IS NULL THEN []
            WHEN loser.{field} IS :: LIST<ANY> THEN loser.{field}
            ELSE [loser.{field}] END AS legacy_items
WITH keeper, loser,
     [value IN legacy_items
      WHERE value IS NOT NULL AND toString(value) <> '' | toString(value)] AS legacy_values
FOREACH (_ IN CASE WHEN size(legacy_values) > 0 THEN [1] ELSE [] END |
  SET keeper.{field} = reduce(values = [], value IN legacy_values |
      CASE WHEN value IN values THEN values ELSE values + value END)
)
"""
    for field in LEGACY_METADATA_FIELDS
)
