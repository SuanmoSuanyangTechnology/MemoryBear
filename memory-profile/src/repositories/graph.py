"""Tenant-filtered Neo4j analytics queries."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from src.common.vocabulary import EMOTION_TYPE_STORAGE_VALUES, SUPPORTED_NODE_TYPES
from src.infrastructure.cypher.entity import SEMANTIC_EXPLICIT_COUNT_QUERY
from src.infrastructure.cypher.graph import (
    EXPLICIT_MEMORY_GRAPH_QUERY,
    GRAPH_EDGES_QUERY,
    GRAPH_MEMORY_COUNTS_QUERY,
    WORKSPACE_FALLBACK_STATISTICS_QUERY,
    build_centered_nodes_query,
    build_graph_count_by_type_query,
    build_nodes_by_type_query,
)
from src.infrastructure.cypher.memory_summary import EPISODIC_MEMORY_COUNT_QUERY
from src.infrastructure.cypher.scene_community import (
    COMMUNITY_GRAPH_EDGES_QUERY,
    COMMUNITY_GRAPH_NODES_QUERY,
    COMMUNITY_GRAPH_ROWS_QUERY,
    SCENE_COMMUNITY_COUNT_QUERY,
)
from src.infrastructure.cypher.statement import (
    EMOTIONAL_MEMORY_COUNT_QUERY,
    SHORT_TERM_COUNT_QUERY,
)
from src.infrastructure.neo4j import Neo4jManager


class MemoryGraphRepository:
    def __init__(self, neo4j: Neo4jManager) -> None:
        self.neo4j = neo4j

    async def _query(self, query: str, **params: Any) -> list[dict[str, Any]]:
        # 会话/访问模式/事务形态统一由 infra 的 Neo4jManager.read_query 决定
        # （为什么不用 driver.execute_query，见该方法的 docstring）。
        return await self.neo4j.read_query(query, **params)

    async def scene_community_count(self, end_user_ids: Sequence[str]) -> int:
        """Count communities for users missing from Elasticsearch."""
        if not end_user_ids:
            return 0
        rows = await self._query(SCENE_COMMUNITY_COUNT_QUERY, ids=list(end_user_ids))
        return int(rows[0]["total"]) if rows else 0

    async def nodes_by_type(
        self, end_user_id: str, node_type: str, limit: int
    ) -> list[dict[str, Any]]:
        if node_type not in SUPPORTED_NODE_TYPES:
            raise ValueError("unsupported node type")
        return await self._query(
            build_nodes_by_type_query(node_type), end_user_id=end_user_id, limit=limit
        )

    async def centered_nodes(
        self, end_user_id: str, center_node_id: str, depth: int, limit: int
    ) -> list[dict[str, Any]]:
        return await self._query(
            build_centered_nodes_query(depth),
            end_user_id=end_user_id,
            center_node_id=center_node_id,
            limit=limit,
        )

    async def count_type(self, end_user_id: str, node_type: str) -> int:
        if node_type not in SUPPORTED_NODE_TYPES:
            raise ValueError("unsupported node type")
        rows = await self._query(
            build_graph_count_by_type_query(node_type),
            end_user_id=end_user_id,
        )
        return int(rows[0]["count"] if rows else 0)

    async def edges(self, end_user_id: str, node_ids: list[str]) -> list[dict[str, Any]]:
        if not node_ids:
            return []
        return await self._query(
            GRAPH_EDGES_QUERY,
            end_user_id=end_user_id,
            node_ids=node_ids,
        )

    async def community_graph_rows(self, end_user_id: str) -> list[dict[str, Any]]:
        """社区 / 实体 / 关系的原始行。

        ``c`` / ``e`` / ``e2`` 只取响应会用到的字段（:data:`COMMUNITY_GRAPH_NODE_FIELDS`
        / :data:`COMMUNITY_GRAPH_ENTITY_FIELDS`），因为 ``properties()`` 会把
        ``Community.summary_embedding``、``ExtractedEntity.name_embedding`` 这类
        1024 维向量一并序列化回传，而 service 层随即丢弃。``r`` 保持全量：它的属性
        会整体进入响应的 ``edges[].properties``。

        注意：map projection 会把「属性不存在」表示为 ``null``（``properties()``
        则是直接不返回该键），所以 service 层按「值为 null」而非「键是否存在」过滤。
        """

        return await self._query(
            COMMUNITY_GRAPH_ROWS_QUERY,
            end_user_id=end_user_id,
        )

    async def community_nodes(self, end_user_id: str) -> list[dict[str, Any]]:
        return await self._query(
            COMMUNITY_GRAPH_NODES_QUERY,
            end_user_id=end_user_id,
        )

    async def community_edges(self, end_user_id: str) -> list[dict[str, Any]]:
        return await self._query(
            COMMUNITY_GRAPH_EDGES_QUERY,
            end_user_id=end_user_id,
        )

    async def memory_counts(self, end_user_id: str) -> dict[str, int]:
        """三类图计数：一条查询取回同一快照下的 episodic / semantic / emotional。

        与 :class:`MemoryStatisticsRepository` 的合并查询是同一取舍：三个计数各自
        的真实 DB 工作都很小，开销主要在「开 session + 占一条池连接 + 一次往返」，
        合并后每请求从 3 次往返/3 条连接降到 1 次，且三个数字来自同一事务快照。

        单指标方法（:meth:`episodic_count` 等）保留为回落路径：合并查询里的任一
        子查询失败（例如脏 ``emotion_type`` 触发类型错误）时，服务层改为逐指标
        查询，仍能保留「单个指标失败只把该项降级为 0」的语义。
        """

        rows = await self._query(
            GRAPH_MEMORY_COUNTS_QUERY,
            end_user_id=end_user_id,
            emotion_types=list(EMOTION_TYPE_STORAGE_VALUES),
        )
        row = rows[0] if rows else {}
        return {
            "episodic": int(row.get("episodic_count") or 0),
            "semantic_explicit": int(row.get("explicit_entity_count") or 0),
            "emotional": int(row.get("emotional_count") or 0),
        }

    async def episodic_count(self, end_user_id: str) -> int:
        rows = await self._query(
            EPISODIC_MEMORY_COUNT_QUERY,
            end_user_id=end_user_id,
        )
        return int(rows[0]["count"] if rows else 0)

    async def semantic_explicit_count(self, end_user_id: str) -> int:
        """显性语义记忆数：``is_explicit_memory=true`` 的 ``ExtractedEntity``。

        api ``MemoryBaseService.get_explicit_memory_count`` 的语义侧**不带**软删除
        条件，于是同一个接口里两个加数口径不一致（情景侧 ``episodic_count`` 带、
        语义侧不带），``EXPLICIT_MEMORY`` 会把已遗忘的实体一并算进去。这里与情景侧、
        与 graph_data 各类型查询统一取「未软删除」——**这是对 api 的有意偏离**，
        改回去之前请先确认前端要的是哪套数字。

        代价实测（单用户 608 个实体）：规划器仍走 ``user_extracted_entity(end_user_id)``
        索引，``delete_at`` 由 Filter 逐行判定，DB accesses 1217 → 1275（+58），
        索引项数不变，只是结果从 58 收敛到真实未删除的 1 个。
        """

        rows = await self._query(
            SEMANTIC_EXPLICIT_COUNT_QUERY,
            end_user_id=end_user_id,
        )
        return int(rows[0]["count"] if rows else 0)

    async def emotional_count(self, end_user_id: str) -> int:
        """情绪记忆数：只统计归一化后落在 10 桶内的情绪。

        api 侧由 ``EmotionRepository.get_emotion_tags`` 按原始值分组、再由
        ``EmotionAnalyticsService`` 归并到 10 桶后求和，无法归一化的脏值被丢弃；
        这里把同一规则下推到 Cypher，省掉一次分组往返。
        """
        rows = await self._query(
            EMOTIONAL_MEMORY_COUNT_QUERY,
            end_user_id=end_user_id,
            emotion_types=list(EMOTION_TYPE_STORAGE_VALUES),
        )
        return int(rows[0]["count"] if rows else 0)

    async def workspace_fallback_statistics(
        self,
        end_user_ids: list[str],
    ) -> dict[str, int]:
        """Count legacy memory metrics for users selected by the service fallback.

        emotion_type uses the same existence filter as the ES aggregation.
        """

        if not end_user_ids:
            return {
                "explicit_entity_count": 0,
                "emotional_count": 0,
            }
        rows = await self._query(
            WORKSPACE_FALLBACK_STATISTICS_QUERY,
            end_user_ids=list(end_user_ids),
        )
        row = rows[0] if rows else {}
        return {
            "explicit_entity_count": int(row.get("explicit_entity_count") or 0),
            "emotional_count": int(row.get("emotional_count") or 0),
        }

    async def short_term_count(self, end_user_ids: Sequence[str], now: datetime) -> int:
        """Count eligible Statements for users absent from ES or after an ES failure."""
        if not end_user_ids:
            return 0
        rows = await self._query(
            SHORT_TERM_COUNT_QUERY,
            end_user_ids=list(end_user_ids),
            now=now,
            window_start=now - timedelta(hours=72),
            window_end=now + timedelta(hours=72),
        )
        return int(rows[0]["total"]) if rows else 0

    async def explicit_memory_rows(self, end_user_ids: list[str]) -> list[dict]:
        return await self._query(
            EXPLICIT_MEMORY_GRAPH_QUERY, end_user_ids=end_user_ids
        )
