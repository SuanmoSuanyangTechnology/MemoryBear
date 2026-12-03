"""
MemoryService — 记忆模块统一入口（Facade）

所有外部调用方（controllers、Celery tasks、API service）只依赖此类。

职责：
- 接收已加载的 MemoryConfig，选择并调用对应的 Pipeline
- 暴露 write / read / pilot_write / forget / reflection 等实例方法
- create_long_term_memory_tool 创建长期记忆检索工具
"""

import logging
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional

from sqlalchemy.orm import Session

from app.core.memory.enums import SearchStrategy, StorageType
from app.core.memory.models.message_models import DialogData
from app.core.memory.models.service_models import LongTermMemoryInput, MemoryContext, MemorySearchResult
from app.core.memory.pipelines.forgetting_pipeline import ForgettingPipeline
from app.core.memory.pipelines.memory_read import ReadPipeLine
from app.core.memory.pipelines.pilot_write_pipeline import PilotWriteResult
from app.core.memory.pipelines.write_pipeline import WriteResult
from app.core.usage_context import bind_usage
from app.db import get_db_read, get_async_db_context
from app.services.memory_config_service import MemoryConfigService

logger = logging.getLogger(__name__)


class MemoryService:
    """记忆模块统一入口

    所有外部调用方（controllers、Celery tasks、API service）只依赖此类。

    设计决策：
    - __init__ 接收已加载的 MemoryConfig（而非 config_id），
      配置加载的职责留在调用方（MemoryAgentService），
      因为调用方需要 config 做其他事情（如感知记忆处理）。
    - 未实现的方法抛出 NotImplementedError，明确标记待实现状态。

    异步初始化：
    - 推荐使用 ``await MemoryService.create(...)`` 工厂方法，避免同步 DB 调用阻塞事件循环。
    - ``__init__`` 仍保留同步路径以兼容存量调用方。
    """

    def __init__(
            self,
            config_id: uuid.UUID | None,
            end_user_id: str,
            workspace_id: str | None = None,
            storage_type: str = "neo4j",
            user_rag_memory_id: str | None = None,
            conversation_id: str | None = None,
            language: str = "zh",
            draft=False,
            app_id: uuid.UUID | None = None,
    ):
        with get_db_read() as db:
            config_service = MemoryConfigService(db)
            memory_config = None
            if config_id is not None:
                memory_config = config_service.load_memory_config(
                    config_id=config_id
                )
        if memory_config is None and storage_type.lower() == "neo4j":
            logger.warning(
                "MemoryService 初始化时未提供 memory config（config_id=None），"
                "write/read/pilot_write 方法将不可用"
            )
        self.ctx = MemoryContext(
            app_id=app_id,
            end_user_id=end_user_id,
            config_id=config_id,
            memory_config=memory_config,
            storage_type=StorageType(storage_type),
            user_rag_memory_id=user_rag_memory_id,
            language=language,
            conversation_id=conversation_id,
            draft=draft
        )

    @classmethod
    async def create(
            cls,
            config_id: uuid.UUID | None,
            end_user_id: str,
            workspace_id: str | None = None,
            storage_type: str = "neo4j",
            user_rag_memory_id: str | None = None,
            conversation_id: str | None = None,
            language: str = "zh",
            draft=False,
            app_id: uuid.UUID | None = None,
    ) -> "MemoryService":
        """Async factory — loads MemoryConfig with true async DB calls.

        Uses ``get_async_db_context()`` + ``load_memory_config_async`` so the
        event loop is never blocked on sync I/O during initialization.

        All parameters mirror ``__init__``.
        """
        instance = object.__new__(cls)
        async with get_async_db_context() as db:
            config_service = MemoryConfigService(db)
            memory_config = None
            if config_id is not None:
                memory_config = await config_service.load_memory_config_async(
                    config_id=config_id
                )

        if memory_config is None and storage_type.lower() == "neo4j":
            logger.warning(
                "MemoryService 初始化时未提供 memory config（config_id=None），"
                "write/read/pilot_write 方法将不可用"
            )

        instance.ctx = MemoryContext(
            app_id=app_id,
            end_user_id=end_user_id,
            config_id=config_id,
            memory_config=memory_config,
            storage_type=StorageType(storage_type),
            user_rag_memory_id=user_rag_memory_id,
            language=language,
            conversation_id=conversation_id,
            draft=draft,
        )
        return instance

    @staticmethod
    async def reembed_end_user_vectors(
        *,
        embedder: Any,
        job_id: str,
        end_user_id: str,
        storage_type: str = "neo4j",
        should_continue: Callable[[], bool] | None = None,
    ) -> Any:
        """通过统一记忆服务入口重算单个 end_user 的存量向量。

        MemoryService 持有存储生命周期；引擎内部的任务失效异常
        （``JobSupersededError``）直接向上透传，上层统一用该异常判断是否停止写入。

        RAG 空间不经过图侧 scan/write 路由，改走独立索引的重算实现。
        """
        if str(storage_type or "").strip().lower() == "rag":
            from app.core.memory.rag.reembedding import (
                rebuild_rag_end_user_vectors,
            )

            return await rebuild_rag_end_user_vectors(
                embedder=embedder,
                job_id=job_id,
                end_user_id=end_user_id,
                should_continue=should_continue,
            )

        from app.core.memory.storage.service import MemoryStorageService
        from app.core.memory.storage_services.reembedding_engine.rebuilder import (
            rebuild_end_user_vectors,
        )

        storage = await MemoryStorageService.create_graph_write_only()
        try:
            return await rebuild_end_user_vectors(
                storage=storage,
                embedder=embedder,
                job_id=job_id,
                end_user_id=end_user_id,
                should_continue=should_continue,
            )
        finally:
            await storage.close()

    # ──────────────────────────────────────────────
    # 静态方法：摄入/派发（不需要实例化，不加载 config）
    # ──────────────────────────────────────────────

    @staticmethod
    async def refresh_user_card_tags(
            end_user_id: str,
            workspace_id: str,
    ) -> Dict[str, Any]:
        """通过统一的记忆服务入口刷新单个用户的名片 Tag 缓存。"""
        from app.core.memory.analytics.user_card_tags import refresh_user_card_tags

        return await refresh_user_card_tags(end_user_id, workspace_id)

    @staticmethod
    @bind_usage("memory_service", "workspace_id", only_if_unbound=True)
    async def ingest_agent_messages(
        conversation_id: str,
        messages: List[Any],
        app_id: str,
        config_id: str = "",
        workspace_id: str = "",
        end_user_id: str = "",
        language: str = "zh",
        storage_type: str = "neo4j",
        user_rag_memory_id: str = "",
    ) -> bool:
        """批量 Agent 消息摄入；RAG 直写知识库，Neo4j 进入任务流水线。

        同一回合的 user + assistant 应通过此入口一次派发，避免两次
        fire-and-forget 造成的 seq 分配竞态（顺序颠倒）。

        每条 message 需带以下属性：
            .id, .role, .content, .created_at, .meta_data, .should_memorize
        """
        from app.core.memory.pipelines.dispatcher import ingest_agent_messages
        return await ingest_agent_messages(
            conversation_id=conversation_id,
            messages=messages,
            app_id=app_id,
            config_id=config_id,
            workspace_id=workspace_id,
            end_user_id=end_user_id,
            language=language,
            storage_type=storage_type,
            user_rag_memory_id=user_rag_memory_id,
        )

    @staticmethod
    @bind_usage("memory_service", "workspace_id", only_if_unbound=True)
    async def ingest_workflow_messages(
        messages: List[dict],
        conversation_id: str,
        end_user_id: str,
        config_id: str,
        workspace_id: str,
        language: str = "zh",
        storage_type: str = "neo4j",
        user_rag_memory_id: str = "",
    ) -> None:
        """Workflow 消息摄入；RAG 直写知识库，Neo4j 进入任务流水线。"""
        from app.core.memory.pipelines.dispatcher import ingest_workflow_messages
        await ingest_workflow_messages(
            messages=messages,
            conversation_id=conversation_id,
            end_user_id=end_user_id,
            config_id=config_id,
            workspace_id=workspace_id,
            language=language,
            storage_type=storage_type,
            user_rag_memory_id=user_rag_memory_id,
        )

    @staticmethod
    @bind_usage("memory_service", "workspace_id", only_if_unbound=True)
    async def dispatch_api_service_async(
        messages: List[dict],
        end_user_id: str,
        config_id: str,
        workspace_id: str,
        language: str = "zh",
        storage_type: str = "neo4j",
    ) -> List[str]:
        """API Service 异步写入入口。"""
        from app.core.memory.pipelines.dispatcher import dispatch_api_service_async
        return await dispatch_api_service_async(
            messages=messages,
            end_user_id=end_user_id,
            config_id=config_id,
            workspace_id=workspace_id,
            language=language,
            storage_type=storage_type,
        )

    @staticmethod
    @bind_usage("memory_service", "workspace_id", only_if_unbound=True)
    async def dispatch_mcp_write(
        message: str,
        end_user_id: str,
        config_id: uuid.UUID,
        workspace_id: str,
        storage_type: str = "neo4j",
        dialog_at: str = "",
    ) -> str:
        """MCP 单条消息写入入口。

        根据 storage_type 选择走 RAG 或 Neo4j 路径。

        Args:
            message: 用户消息内容
            end_user_id: 终端用户 ID
            config_id: 记忆配置 ID
            workspace_id: 工作空间 ID
            storage_type: 存储类型 ("neo4j" | "rag")
            dialog_at: 对话发生时间（ISO 8601）

        Returns:
            派发的任务 msg_id（RAG 路径返回调度层消息 id）
        """
        from app.core.memory.pipelines.dispatcher import dispatch_mcp_write

        return await dispatch_mcp_write(
            message=message,
            end_user_id=end_user_id,
            config_id=config_id,
            workspace_id=workspace_id,
            storage_type=storage_type,
            dialog_at=dialog_at,
        )

    @staticmethod
    async def dispatch_flush_conversation(conversation_id: str) -> int:
        """Flush 兜底任务派发。"""
        from app.core.memory.pipelines.dispatcher import dispatch_flush_conversation
        return await dispatch_flush_conversation(conversation_id)

    @staticmethod
    async def delete_node_by_element_id(
        element_id: str,
        end_user_id: str,
        operator: uuid.UUID,
    ) -> bool:
        """通过 elementId 删除 Neo4j 图节点（同时 DETACH DELETE 关联边）。"""
        from app.core.memory.models.service_models import MemoryContext
        from app.core.memory.pipelines.forgetting_pipeline import ForgettingPipeline

        pipeline = ForgettingPipeline(MemoryContext(end_user_id=end_user_id))
        return await pipeline.delete_node_by_element_id(
            element_id=element_id,
            end_user_id=end_user_id,
            operator=operator,
        )

    @staticmethod
    async def delete_all_nodes_by_end_user_id(end_user_id: str) -> int:
        """删除指定用户的全部记忆。

        - RAG 空间：删除独立索引中该宿主的消息，返回条数。
        - 图空间：删除 Neo4j 记忆节点和边，返回节点数。
        - 归属无法判定（宿主不存在 / 未关联 workspace）：两种存储都清理，
          返回「删除条目总数」（RAG 消息条数 + 图节点数）。

        注意返回值口径：RAG 分支统计的是「消息条数」，图侧统计的是「节点数」；
        正常分支只会命中其中一种，只有归属未知的兜底分支才会相加，
        结果仅用于粗略反馈，调用方不应把它当作单一存储的精确计数做对账。
        """
        from app.core.memory.models.service_models import MemoryContext
        from app.core.memory.pipelines.forgetting_pipeline import ForgettingPipeline

        from sqlalchemy import select

        try:
            end_user_uuid = uuid.UUID(str(end_user_id))
        except (ValueError, TypeError, AttributeError):
            # 非法 id 不应继续走删除分支：用原始字符串去 ES term 查询没有意义，
            # 同时再跑一遍图删除只会放大误操作面。直接返回 0 并留 error 日志
            logger.error(
                "[MemoryService] invalid end_user_id, abort delete: %s",
                end_user_id,
            )
            return 0

        # ES term 查询与图节点都按规范形式写入（各写入入口均已解析为
        # str(end_user.id)）；这里统一用解析后的规范 id，避免调用方传入
        # 大写/无连字符 UUID 时精确匹配查不到文档、静默漏删
        canonical_end_user_id = str(end_user_uuid)

        async with get_async_db_context() as db:
            from app.models.end_user_model import EndUser
            from app.models.workspace_model import Workspace

            # 同时取 workspace 主键与 storage_type：只取 storage_type 时，
            # 「宿主/空间不存在」与「storage_type 为 NULL」都会得到 None，
            # 无法区分。仓库其他读取路径约定 NULL 视为 neo4j
            # （见 end_user_repository 的 Workspace.storage_type.is_(None)），
            # 空间确实存在时按该口径归一，避免误入双删兜底
            row = (
                await db.execute(
                    select(Workspace.id, Workspace.storage_type)
                    .join(EndUser, EndUser.workspace_id == Workspace.id)
                    .where(EndUser.id == end_user_uuid)
                )
            ).first()

        if row is not None and row[1] is None:
            storage_type = "neo4j"
        else:
            storage_type = row[1] if row is not None else None

        normalized_type = str(storage_type or "").strip().lower()
        if normalized_type not in ("rag", "neo4j"):
            # 查不到归属（宿主不存在 / 未关联 workspace）或取值无法识别时，
            # 不能默认当成图空间：RAG 记忆只在 ES 里，落到图分支会静默漏删。
            # 归属未知时两种存储都尝试清理，任一失败也不阻断另一条路径。
            logger.warning(
                "[MemoryService] storage_type unresolved, delete both rag and graph: "
                "end_user=%s, storage_type=%r",
                end_user_id,
                storage_type,
            )
            from app.core.memory.rag.storage_ops import delete_messages_by_end_user

            # 两种存储都尝试清理，但失败必须上抛：调用层拿到返回值后会立刻
            # finalize_memory_delete，吞掉 RAG 失败会留下「宿主已删除、ES 记忆
            # 仍在」且没有重试入口。删除本身幂等，交由调用方重试收敛
            rag_error: Exception | None = None
            try:
                rag_deleted = await delete_messages_by_end_user(canonical_end_user_id)
            except Exception as exc:
                logger.error(
                    "[MemoryService] fallback rag delete failed: end_user=%s, err=%s",
                    end_user_id,
                    exc,
                    exc_info=True,
                )
                rag_deleted = 0
                rag_error = exc

            pipeline = ForgettingPipeline(
                MemoryContext(end_user_id=canonical_end_user_id)
            )
            try:
                graph_deleted = await pipeline.delete_all_nodes_by_end_user_id(
                    canonical_end_user_id
                )
            except Exception as exc:
                # 图侧失败必须上抛，不能按 0 吞掉：调用层（memory_storage_controller）
                # 拿到返回值后会立刻把宿主落库为 is_active=False / memory_count=0
                # （finalize_memory_delete_async），吞异常会留下「用户显示已删除、
                # 图记忆仍在」且再无重试入口。删除本身是幂等的，交由调用方重试收敛
                logger.error(
                    "[MemoryService] fallback graph delete failed: end_user=%s, err=%s",
                    end_user_id,
                    exc,
                    exc_info=True,
                )
                raise
            logger.info(
                "[MemoryService] fallback delete done: end_user=%s "
                "rag_messages=%s graph_nodes=%s",
                end_user_id,
                rag_deleted,
                graph_deleted,
            )
            if rag_error is not None:
                # 图侧已尽量清理，但 RAG 失败仍要上抛，交由调用方重试
                raise rag_error
            # 两者单位不同（消息条数 vs 节点数），只能加总用于「删除条目总数」
            # 的粗略反馈；正常分支按 storage_type 只命中一种，不会出现混算
            return rag_deleted + graph_deleted

        if normalized_type == "rag":
            from app.core.memory.rag.storage_ops import delete_messages_by_end_user

            return await delete_messages_by_end_user(canonical_end_user_id)

        pipeline = ForgettingPipeline(
            MemoryContext(end_user_id=canonical_end_user_id)
        )
        return await pipeline.delete_all_nodes_by_end_user_id(
            canonical_end_user_id
        )

    # ──────────────────────────────────────────────
    # 实例方法：写入执行（由 write_message_task 调用）
    # ──────────────────────────────────────────────

    async def write(
            self,
            target_message: dict,
            context_before: List[dict] = None,
            context_after: List[dict] = None,
            conversation_id: str = "",
            message_seq: int = 0,
            language: str = "zh",
            ref_id: str = "",
            is_pilot_run: bool = False,
            skip_cursor_advance: bool = False,
            dispatch_at: str = "",
            source: str = "",
            progress_callback: Optional[
                Callable[[str, str, Optional[Dict[str, Any]]], Awaitable[None]]
            ] = None,
    ) -> "WriteResult":
        """写入记忆：对话 → 萃取 → 存储 → 聚类 → 摘要

        Args:
            target_message: 目标消息 {"role": "user", "content": "...", "dialog_at": "..."}
            context_before: 上文消息列表（按 message_seq 升序）
            context_after: 下文消息列表（按 message_seq 升序）
            conversation_id: 对话 ID
            message_seq: 目标消息的 message_seq
            language: 语言 ("zh" | "en")
            ref_id: 引用 ID，为空则自动生成
            is_pilot_run: 试运行模式（只萃取不写入）
            skip_cursor_advance: 跳过 write_cursor 推进（直接写入路径）
            dispatch_at: 任务派发时刻的 UTC ISO 8601 时间戳
            source: 写入来源（agent/service_api/mcp/workflow），用于快照路径和节点 ID 生成
            progress_callback: 可选的进度回调

        Returns:
            WriteResult 包含状态和统计信息
        """
        if self.ctx.memory_config is None:
            raise RuntimeError("MemoryService.write() 需要 memory_config，但当前实例未加载配置")
        from app.core.memory.pipelines.write_pipeline import WritePipeline

        pipeline = WritePipeline(
            memory_config=self.ctx.memory_config,
            end_user_id=self.ctx.end_user_id,
            language=language,
            progress_callback=progress_callback,
        )
        return await pipeline.run(
            target_message=target_message,
            context_before=context_before,
            context_after=context_after,
            conversation_id=conversation_id,
            message_seq=message_seq,
            ref_id=ref_id,
            is_pilot_run=is_pilot_run,
            skip_cursor_advance=skip_cursor_advance,
            dispatch_at=dispatch_at,
            source=source,
        )

    async def fast_write(
            self,
            target_message: dict,
            conversation_id: str = "",
            message_seq: int = 0,
            source: str = "",
            dispatch_at: str = "",
            scene_context=None,
    ) -> dict:
        """快速写入记忆：清洗 → Embedding → 写入 :Dialogue 节点

        与 self.write() 并列，复用 __init__/create 已加载到 self.ctx 的 memory_config，
        构造并驱动 FastWritePipeline（不重复加载配置）。

        Args:
            target_message: 目标消息 {"role": "user", "content": "...", "dialog_at": "..."}
            conversation_id: 对话 ID（会话类入口非空，用于确定性 ID 生成）
            message_seq: 目标消息的 message_seq
            source: 写入来源（agent/service_api/mcp/workflow），用于节点 ID 生成
            dispatch_at: 任务派发时刻的 UTC ISO 8601 时间戳，用于 created_at 时间降级

        Returns:
            dict: {"status": "success"|"dropped", "dialog_id": str | None}

        Raises:
            RuntimeError: 当前实例未加载 memory_config
        """
        from app.core.memory.pipelines.fast_write_pipeline import FastWritePipeline

        if self.ctx.memory_config is None:
            raise RuntimeError("MemoryService.fast_write() 需要 memory_config，但当前实例未加载配置")
        pipeline = FastWritePipeline(
            memory_config=self.ctx.memory_config,
            end_user_id=self.ctx.end_user_id,
            language=self.ctx.language,
        )
        return await pipeline.run(
            target_message=target_message,
            conversation_id=conversation_id,
            message_seq=message_seq,
            source=source,
            dispatch_at=dispatch_at,
            scene_context=scene_context,
        )

    async def pilot_write(
            self,
            chunked_dialogs: List["DialogData"],
            language: str = "zh",
            progress_callback: Optional[
                Callable[[str, str, Optional[Dict[str, Any]]], Awaitable[None]]
            ] = None,
    ) -> "PilotWriteResult":
        """试运行写入：只执行萃取链路，不写入 Neo4j

        Args:
            chunked_dialogs: 预处理 + 分块后的 DialogData 列表
            language: 语言 ("zh" | "en")
            progress_callback: 可选的进度回调

        Returns:
            PilotWriteResult 包含萃取结果、图构建结果和去重结果
        """
        from app.core.memory.pipelines.pilot_write_pipeline import PilotWritePipeline

        if self.ctx.memory_config is None:
            raise RuntimeError("MemoryService.pilot_write() 需要 memory_config，但当前实例未加载配置")
        pipeline = PilotWritePipeline(
            memory_config=self.ctx.memory_config,
            end_user_id=self.ctx.end_user_id,
            language=language,
            progress_callback=progress_callback,
        )
        return await pipeline.run(chunked_dialogs)

    async def read(
            self,
            query: str,
            search_switch: SearchStrategy,
            history: list | None = None,
            limit: int = 10,
            includes: list | None = None,
            skip_summary: bool = False,
            enable_rerank: bool = False,
            record_display: bool = False,
            include_metadata: bool = True,
    ) -> MemorySearchResult:
        """检索记忆。

        Args:
            record_display: 是否记录读取展示卡片。
            include_metadata: 是否将用户画像 metadata 节点拼入检索结果。
                画像仍用于拆题与摘要生成，只影响返回的 memories。
        """
        if history is None:
            history = []
        if self.ctx.memory_config is None:
            raise RuntimeError("MemoryService.read() 需要 memory_config，但当前实例未加载配置")
        retrieval_operation_id = uuid.uuid4().hex
        return await ReadPipeLine(self.ctx).run(
            query,
            search_switch,
            history,
            limit,
            includes=includes,
            skip_summary=skip_summary,
            enable_rerank=enable_rerank,
            record_display=record_display,
            include_metadata=include_metadata,
            retrieval_operation_id=retrieval_operation_id,
        )

    async def forget(self) -> dict:
        return await ForgettingPipeline(self.ctx).run()

    async def run_reflection_layer2(self, language: str = "zh") -> dict:
        """反思引擎 Layer 2 离线巡检

        由 Celery 定时任务调用（每 10 分钟），执行描述合并等子问题。
        """
        from app.core.memory.pipelines.reflection_pipeline import ReflectionPipeline

        pipeline = ReflectionPipeline(
            memory_config=self.ctx.memory_config,
            end_user_id=self.ctx.end_user_id,
            language=language,
        )
        return await pipeline.run_layer2(baseline=self.ctx.memory_config.reflexion_baseline or "HYBRID")

    async def run_dedup_full_scan(self) -> Dict[str, Any]:
        """反思引擎 Layer 2 — 去重方案B低频全量扫描去重（单用户入口）

        由 Celery 定时任务调用（每天）。
        """
        from app.core.memory.pipelines.reflection_pipeline import ReflectionPipeline

        pipeline = ReflectionPipeline(
            memory_config=self.ctx.memory_config,
            end_user_id=self.ctx.end_user_id,
            language="zh",
        )
        return await pipeline.run_dedup_full_scan(baseline=self.ctx.memory_config.reflexion_baseline or "HYBRID")

    async def run_reflection_layer3(self) -> dict:
        """反思引擎 Layer 3 知识综合

        由 Celery 定时任务调用（每天一次）。
        TODO: Observation 合成、Opinion 演化、模式反馈
        """
        raise NotImplementedError("Layer 3 尚未实现")

    # async def cluster(self, new_entity_ids: list[str] = None) -> None:
    #     """聚类：全量初始化或增量更新社区"""
    #     raise NotImplementedError("ClusteringPipeline 尚未实现")


def create_long_term_memory_tool(
        memory_config: Dict[str, Any],
        end_user_id: str,
        workspace_id: uuid.UUID | None,
        storage_type: Optional[str] = None,
        user_rag_memory_id: Optional[str] = None,
        memory_name: Optional[str] = None,
        config_id: uuid.UUID | None = None,
        app_id: uuid.UUID | None = None,
        db: Optional[Session] = None,
):
    """创建长期记忆检索工具。

    若未启用或缺少用户 ID 则返回 None。

    Args:
        memory_config: 记忆配置字典（来自 app_releases.config.memory）
        end_user_id: 用户 ID
        workspace_id: 工作空间 ID
        storage_type: 存储类型（可选）
        user_rag_memory_id: 用户 RAG 记忆 ID（可选）
        memory_name: 记忆配置名称（可选，若提供 db 则自动查询）
        db: 数据库会话（可选，用于自动查询 memory_name）

    Returns:
        长期记忆工具，或 None
    """
    if not memory_config or not memory_config.get("enabled") or not end_user_id:
        return None

    from langchain.tools import tool

    if config_id is None and workspace_id:
        try:
            with get_db_read() as read_db:
                config_id = MemoryConfigService(read_db).get_workspace_active_config_id(workspace_id)
        except Exception:
            logger.warning("按工作空间解析长期记忆配置失败", exc_info=True)

    # 若未显式传入 memory_name 但提供了 db，则自动查询
    if not memory_name and config_id and db is not None:
        try:
            from app.models import MemoryConfig
            mc = db.query(MemoryConfig.config_name).filter(
                MemoryConfig.config_id == config_id
            ).first()
            memory_name = mc.config_name if mc else None
        except Exception:
            pass

    logger.info(
        f"创建长期记忆工具，配置: end_user_id={end_user_id}, "
        f"workspace_id={workspace_id}, active_config_id={config_id}, storage_type={storage_type}"
    )

    @tool(args_schema=LongTermMemoryInput)
    async def long_term_memory(question: str, search_mode: str) -> str:
        """检索用户的历史记忆，用于了解其背景、偏好和过往对话。

        适用：用户询问历史/个人信息或偏好，或需基于历史上下文做个性化判断。
        不适用：寒暄、纯任务请求(写代码/翻译)、用户已给全信息、纯创作类任务。
        """
        logger.info(f" 长期记忆工具被调用！question={question}, user={end_user_id}")
        try:
            memory_service = await MemoryService.create(
                config_id,
                end_user_id,
                workspace_id=workspace_id,
                storage_type=storage_type or "neo4j",
                user_rag_memory_id=user_rag_memory_id,
                app_id=app_id,
            )
            search_result = await memory_service.read(
                question,
                SearchStrategy(search_mode),
                record_display=True,
            )
            long_term_memory._tool_failed = False
            return f"检索到以下历史记忆：\n\n{search_result.content}"
        except Exception as e:
            long_term_memory._tool_failed = True
            logger.error("长期记忆检索失败", extra={"error": str(e), "error_type": type(e).__name__})
            return "记忆检索失败，请稍后重试。"

    long_term_memory._tool_meta = {
        "tool_type": "long_term_memory",
        "sources": [{"id": str(config_id), "name": memory_name or str(config_id)}],
    }
    return long_term_memory
