from __future__ import annotations

import asyncio
import logging
import time
import uuid

from app.core.memory.alerts import enqueue_memory_retrieval_alert_safely
from app.core.memory.enums import Neo4jNodeType, SearchStrategy, StorageType
from app.core.memory.exceptions import (
    MemoryRetrievalBusinessError,
    MemoryRetrievalImpact,
)
from app.core.memory.models.service_models import MemorySearchResult
from app.core.memory.pipelines.base_pipeline import BasePipeline, ModelClientMixin
from app.core.memory.read_services.generate_engine.query_preprocessor import QueryPreprocessor
from app.core.memory.read_services.generate_engine.retrieval_summary import RetrievalSummaryProcessor
from app.core.memory.read_services.search_engine.content_search import (
    Neo4jSearchService,
    RAGSearchService,
    HistorySearchService,
    MetaSearchService
)
from app.core.memory.read_services.search_engine.quick_retrieval_dedup import (
    QUICK_SEARCH_ENTITY_LIMIT,
    log_quick_retrieval_dedup_safely,
)
from app.core.memory.read_services.search_engine.community_search import COMMUNITY_DEFAULTS
from app.core.memory.retrieval_trace.models import RetrievalExecutionTrace
from app.core.memory.retrieval_trace.stage_events import emit_memory_stage
from app.core.memory.retrieval_trace.stage_projection import (
    project_memory_items,
    project_profile_data,
    profile_has_content,
    project_relation_items,
    project_result_items,
)
from app.core.memory.storage.enums import MemoryNodeType
from app.core.models import RedBearChatModel
from app.core.utils.datetime_utils import utcnow_naive
from app.db import get_async_db_context
from app.repositories.memory_short_repository import ShortTermMemoryRepository
from app.schemas.memory_retrieval_display_schema import (
    RETRIEVE_SEARCH_MODES,
    RetrieveDisplayTask,
)
from app.schemas.model_schema import ModelInfo
from app.services.memory_retrieval_display_queue import MemoryRetrievalDisplayQueue
from app.services.memory_retrieval_display_service import (
    build_retrieve_snapshot,
    clean_query_for_display,
)
from app.services.model_service import ModelConfigService

logger = logging.getLogger(__name__)


async def _run_with_semaphore(coro):
    """直接执行协程（并发限制已关闭）。"""
    return await coro


def _safe_merge_results(
        results: list,
        label: str,
        *,
        on_error,
) -> MemorySearchResult:
    """合并搜索结果列表，跳过异常项并记录警告。"""
    merged = MemorySearchResult(memories=[])
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            if isinstance(result, MemoryRetrievalBusinessError):
                on_error(result.with_impact(MemoryRetrievalImpact.INCOMPLETE))
            logger.warning(f"[DeepRead] {label} search error (question #{i}): {result}")
        elif isinstance(result, MemorySearchResult):
            merged = merged + result
    return merged


def _aggregate_branch_status(statuses: list[str]) -> str:
    if not statuses:
        return "skipped"
    if all(status == "skipped" for status in statuses):
        return "skipped"
    if all(status == "failed" for status in statuses):
        return "failed"
    if any(status in {"failed", "degraded"} for status in statuses):
        return "degraded"
    return "completed"


def _merge_execution_traces(results: list, *, merged_count: int) -> RetrievalExecutionTrace:
    """聚合多 Query 的执行状态，不参与结果合并和排序。"""
    traces = [
        result.execution_trace
        for result in results
        if isinstance(result, MemorySearchResult) and result.execution_trace is not None
    ]
    reasons = [reason for trace in traces for reason in trace.degraded_reasons]
    has_failed_subquery = any(isinstance(result, Exception) for result in results)
    if has_failed_subquery:
        reasons.append("subquery_failed")
    keyword_status = _aggregate_branch_status([trace.keyword_status for trace in traces])
    semantic_status = _aggregate_branch_status([trace.semantic_status for trace in traces])
    if has_failed_subquery:
        keyword_status = "failed" if keyword_status == "skipped" else "degraded"
        semantic_status = "failed" if semantic_status == "skipped" else "degraded"
    return RetrievalExecutionTrace(
        keyword_status=keyword_status,
        semantic_status=semantic_status,
        rerank_status=_aggregate_branch_status([trace.rerank_status for trace in traces]),
        keyword_hit_count=sum(trace.keyword_hit_count for trace in traces),
        semantic_hit_count=sum(trace.semantic_hit_count for trace in traces),
        raw_hit_count=sum(trace.raw_hit_count for trace in traces),
        merged_count=merged_count,
        degraded_reasons=list(dict.fromkeys(reasons)),
    )


def _attach_matched_queries(final_result: MemorySearchResult, source_results: list) -> None:
    """给最终保留候选补充命中 Query，不改变原有去重和合并语义。"""
    query_map: dict[tuple[str, str], list[str]] = {}
    for result in source_results:
        if not isinstance(result, MemorySearchResult):
            continue
        for memory in result.memories:
            if memory.query:
                key = (memory.source.value, str(memory.id))
                query_map.setdefault(key, []).append(str(memory.query))
    for memory in final_result.memories:
        trace = memory.retrieval_trace
        if trace is None:
            continue
        key = (memory.source.value, str(memory.id))
        trace.matched_queries = list(dict.fromkeys(query_map.get(key, trace.matched_queries)))


class ReadPipeLine(ModelClientMixin, BasePipeline):
    def __init__(self, ctx):
        super().__init__(ctx)
        self._embedding_client = None
        self._llm_client = None
        self._vision_llm_client = None
        self._audio_llm_client = None
        self._rerank_client = None
        self._run_started_at = 0.0
        self._notification_error: MemoryRetrievalBusinessError | None = None
        self._retrieval_operation_id = ""

    def _record_retrieval_error(self, error: MemoryRetrievalBusinessError) -> None:
        if self._notification_error is None:
            self._notification_error = error

    async def _enqueue_retrieval_alert(self, error: MemoryRetrievalBusinessError) -> None:
        tenant_id = str(getattr(self.ctx.memory_config, "tenant_id", "") or "")
        workspace_id = str(getattr(self.ctx.memory_config, "workspace_id", "") or "")
        try:
            await enqueue_memory_retrieval_alert_safely(
                error,
                operation_id=self._retrieval_operation_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                end_user_id=str(self.ctx.end_user_id),
            )
        except Exception:
            # 双层保护：即使安全上报封装自身回归，也不能改变检索结果或原异常。
            logger.exception(
                "[ReadPipeLine] retrieval alert enqueue escaped safe wrapper; ignored "
                "operation_id=%s",
                self._retrieval_operation_id,
            )

    async def run(
            self,
            query: str,
            search_switch: SearchStrategy,
            history: list,
            limit: int = 10,
            includes=None,
            skip_summary=False,
            enable_rerank: bool = False,
            record_display: bool = False,
            include_metadata: bool = True,
            retrieval_operation_id: str | None = None,
    ) -> MemorySearchResult:
        started_at = time.perf_counter()
        self._run_started_at = started_at
        self._retrieval_operation_id = retrieval_operation_id or uuid.uuid4().hex
        self._notification_error = None
        original_query = query
        query = query.strip() if search_switch == SearchStrategy.COMMUNITY else QueryPreprocessor.process(query)
        if search_switch in {
            SearchStrategy.DEEP,
            SearchStrategy.NORMAL,
            SearchStrategy.QUICK,
            SearchStrategy.EXPRESS,
        }:
            await self._emit_stage("query_preprocessed", {
                "original_query": original_query[:2000],
                "processed_query": query[:2000],
                "will_split": search_switch in {SearchStrategy.DEEP, SearchStrategy.NORMAL},
            })
        # 展示用主问题必须在 deep/normal 的问题拆分之前固定下来
        display_query = clean_query_for_display(query)

        try:
            match search_switch:
                case SearchStrategy.COMMUNITY:
                    res = await self._community_read(query, limit, includes, skip_summary, enable_rerank, history)
                case SearchStrategy.DEEP:
                    res = await self._deep_read(query, history, limit,
                                                includes=includes, skip_summary=skip_summary,
                                                enable_rerank=enable_rerank,
                                                include_metadata=include_metadata)
                case SearchStrategy.NORMAL:
                    res = await self._normal_read(query, history, limit,
                                                  includes=includes, skip_summary=skip_summary,
                                                  enable_rerank=enable_rerank,
                                                  include_metadata=include_metadata)
                case SearchStrategy.QUICK:
                    res = await self._quick_read(query, limit, includes,
                                                 enable_rerank=enable_rerank,
                                                 include_metadata=include_metadata)
                case SearchStrategy.EXPRESS:
                    res = await self._express_read(query, limit, includes,
                                                   include_metadata=include_metadata)
                case SearchStrategy.RECENT:
                    return await self._conv_history()
                case SearchStrategy.META:
                    res = await self._user_meta()
                case _:
                    raise RuntimeError("Unsupported search strategy")
        except Exception:
            # 只做旁路通知，随后原样抛出原检索异常，不改变异常类型和调用栈。
            if self._notification_error is not None:
                await self._enqueue_retrieval_alert(self._notification_error)
            raise

        # 同源去重已在检索层的全局截断前完成，这里只负责写日志：
        # operation_id 只有 pipeline 层持有。
        if search_switch in {SearchStrategy.QUICK, SearchStrategy.EXPRESS} and res.dedup_summary:
            log_quick_retrieval_dedup_safely(
                operation_id=self._retrieval_operation_id,
                search_mode=search_switch.name.lower(),
                before_count=res.dedup_summary.get("before_count", 0),
                after_count=res.dedup_summary.get("after_count", 0),
                suppression_records=res.dedup_summary.get("suppression_records", []),
            )

        if search_switch in [SearchStrategy.QUICK, SearchStrategy.EXPRESS, SearchStrategy.META]:
            await self._emit_result_ready(res, started_at)

        if search_switch in [SearchStrategy.DEEP, SearchStrategy.NORMAL] and not self.ctx.draft:
            await self._save_short_term(query, search_switch, res)

        if record_display:
            self._dispatch_display_record(display_query, search_switch, res)

        if self._notification_error is not None:
            await self._enqueue_retrieval_alert(self._notification_error)

        if res.execution_trace is None:
            res.execution_trace = RetrievalExecutionTrace()
        res.execution_trace.original_query = original_query
        res.execution_trace.processed_query = query
        res.execution_trace.search_switch = search_switch.value
        res.execution_trace.backend = self.ctx.storage_type.value
        res.execution_trace.limit = COMMUNITY_DEFAULTS.evidence_top_k if search_switch == SearchStrategy.COMMUNITY else limit

        return res

    async def _community_read(
            self, query: str, limit: int, includes: list | None,
            skip_summary: bool, enable_rerank: bool, history: list,
    ) -> MemorySearchResult:
        from app.core.error_codes import BizCode
        from app.core.exceptions import BusinessException
        from app.core.memory.exceptions import CommunityRetrievalError
        from app.core.memory.read_services.search_engine.community_search import CommunitySearchService
        from app.core.memory.retrieval_trace.community_trace import log_community_trace, timed_stage
        from app.core.memory.models.community_retrieval_models import CommunityRetrievalTrace
        from app.services.memory_reembed_service import should_degrade_semantic

        cfg = self.ctx.memory_config
        trace = CommunityRetrievalTrace(
            parameters=COMMUNITY_DEFAULTS.as_dict(),
            model_config_id=str(getattr(cfg, "embedding_model_id", "") or ""),
            ignored_compatibility_parameters={
                "limit": limit, "includes": [str(item) for item in includes] if includes else None,
                "skip_summary": skip_summary, "enable_rerank": enable_rerank, "history_count": len(history),
            },
        )
        service = None
        try:
            with timed_stage(trace, "initialization"):
                if self.ctx.storage_type != StorageType.NEO4J:
                    raise CommunityRetrievalError("unsupported_storage")
                if not query:
                    raise CommunityRetrievalError("empty_query")
                if cfg is None or not cfg.workspace_id or not cfg.embedding_model_id:
                    raise CommunityRetrievalError("missing_model_configuration")
                # Unlike legacy modes, a failed readiness lookup must stop this read.
                async with get_async_db_context() as db:
                    not_ready = await should_degrade_semantic(
                        db, workspace_id=cfg.workspace_id, end_user_id=self.ctx.end_user_id,
                        embedding_model_id=cfg.embedding_model_id,
                    )
                    trace.semantic_degraded = not_ready
                    if not not_ready:
                        model = await ModelConfigService.get_model_by_id_async(
                            db, cfg.embedding_model_id, tenant_id=cfg.tenant_id,
                        )
                        trace.model_name = model.name
                embedder = None if not_ready else await self._get_embedding_client()
                recall_service = Neo4jSearchService(
                    self.ctx, embedder=embedder,
                    includes=[MemoryNodeType.SCENE_COMMUNITY, MemoryNodeType.SCENE_SUMMARY],
                    semantic_degraded=not_ready,
                    cosine_score_threshold=COMMUNITY_DEFAULTS.community_min_cosine,
                )
            service = CommunitySearchService(
                recall_candidates=recall_service.recall_candidates,
                end_user_id=self.ctx.end_user_id, embedder=embedder,
                model_config_id=trace.model_config_id, model_name=trace.model_name,
                operation_id=self._retrieval_operation_id,
                semantic_degraded=not_ready,
            )
            service.trace = trace
            return await service.search(query, compatibility_parameters=trace.ignored_compatibility_parameters)
        except Exception as exc:
            reason = (
                str(exc) if isinstance(exc, CommunityRetrievalError)
                else "scan_timeout" if isinstance(exc, TimeoutError)
                else "dependency_failed" if service is not None
                else "initialization_failed"
            )
            if service is None:
                trace.status = "failed"
                trace.error_reason = reason
                log_community_trace(trace, operation_id=self._retrieval_operation_id, end_user_id=self.ctx.end_user_id)
            code = BizCode.BAD_REQUEST if reason in {"empty_query", "unsupported_storage"} else BizCode.MEMORY_READ_FAILED
            message = f"Invalid memory read request: {reason}" if code == BizCode.BAD_REQUEST else "Memory read failed"
            raise BusinessException(message, code, context={"reason": reason}) from exc

    async def _emit_stage(self, stage: str, data: dict) -> None:
        await emit_memory_stage(stage, data)

    @staticmethod
    def _raw_memory_count(results: list) -> int:
        return sum(len(result.memories) for result in results if isinstance(result, MemorySearchResult))

    @staticmethod
    def _raw_relation_count(results: list) -> int:
        return sum(len(result.relations) for result in results if isinstance(result, MemorySearchResult))

    async def _load_profile(self, include_metadata: bool) -> MemorySearchResult:
        """加载用户画像 metadata。

        ``include_metadata=False`` 时完全不加载画像，拆题、摘要与返回结果都
        不会使用画像上下文。
        """
        if not include_metadata:
            return MemorySearchResult(memories=[])
        return await self._user_meta()

    async def _emit_result_ready(self, result: MemorySearchResult, started_at: float) -> None:
        profile_result = MemorySearchResult(memories=[])
        search_result = result
        if result.memories:
            first = result.memories[0]
            # 非深度策略返回扁平列表，只有首项满足用户实体约定时才按画像投影。
            if first.id == getattr(self.ctx, "end_user_id", None) and first.source == Neo4jNodeType.EXTRACTEDENTITY:
                profile_result = MemorySearchResult(memories=[first])
                search_result = MemorySearchResult(memories=result.memories[1:], relations=result.relations)
        items = project_result_items(profile_result, search_result, limit=5)
        await self._emit_stage("result_ready", {
            "duration_ms": max(1, int(round((time.perf_counter() - started_at) * 1000))),
            "total_count": len(result.memories),
            "shown_count": len(items),
            "items": items,
        })

    def _elapsed_ms(self) -> int:
        return max(1, int(round((time.perf_counter() - self._run_started_at) * 1000)))

    def _ensure_run_started(self) -> None:
        if not self._run_started_at:
            self._run_started_at = time.perf_counter()

    def _dispatch_display_record(
            self,
            display_query: str,
            search_switch: SearchStrategy,
            result: MemorySearchResult,
    ) -> None:
        """聚合读取展示快照并非阻塞投递，展示失败时保留检索结果。"""
        search_mode = search_switch.name.lower()
        if search_mode not in RETRIEVE_SEARCH_MODES:
            logger.debug("[ReadPipeLine] 检索方式 %s 不在读取展示白名单内，跳过投递", search_mode)
            return

        try:
            end_user_uuid = uuid.UUID(self.ctx.end_user_id)
        except ValueError:
            logger.warning(
                "[ReadPipeLine] end_user_id 不是合法 UUID，跳过读取展示投递: %s",
                self.ctx.end_user_id,
            )
            return

        memory_config = self.ctx.memory_config
        workspace_uuid = memory_config.workspace_id if memory_config is not None else None
        try:
            snapshot = build_retrieve_snapshot(
                result=result,
                query=display_query,
                language=self.ctx.language,
                search_mode=search_mode,
            )
            if snapshot is None:
                logger.debug("[ReadPipeLine] %s 检索没有可展示内容，跳过投递", search_mode)
                return

            MemoryRetrievalDisplayQueue.enqueue_nowait(
                RetrieveDisplayTask(
                    id=uuid.uuid4(),
                    operation_id=uuid.uuid4(),
                    end_user_id=end_user_uuid,
                    workspace_id=workspace_uuid,
                    search_mode=search_mode,
                    query=snapshot["query"],
                    content=snapshot["content"],
                    occurred_at=utcnow_naive(),
                )
            )
        except Exception as error:  # noqa: BLE001 - 展示投递失败不得中断读取
            logger.warning(
                "[ReadPipeLine] %s 读取展示快照组装或投递失败: %s",
                search_mode,
                type(error).__name__,
            )

    async def _should_degrade_semantic(self) -> bool:
        """判断该 end_user 的存量向量是否尚未用当前 embedding 模型重建完成。

        切换 embedding 底层模型后、重算任务完成前，用新模型向量去搜旧模型空间
        的存量向量会得到语义不相关的结果；此期间应降级为纯全文检索。
        """
        from app.services.memory_reembed_service import should_degrade_semantic

        cfg = self.ctx.memory_config
        workspace_id = getattr(cfg, "workspace_id", None)
        embedding_model_id = getattr(cfg, "embedding_model_id", None)
        if workspace_id is None or embedding_model_id is None:
            return False
        try:
            async with get_async_db_context() as db:
                return await should_degrade_semantic(
                    db,
                    workspace_id=workspace_id,
                    end_user_id=self.ctx.end_user_id,
                    embedding_model_id=embedding_model_id,
                )
        except Exception:
            # 降级判定失败不应阻断检索：按不降级处理，让向量检索照常尝试。
            logger.warning(
                "[ReadPipeLine] degrade check failed, falling back to no degrade",
                exc_info=True,
            )
            return False

    async def _build_retrieval_deps(
            self,
            need_embedder: bool,
            enable_rerank: bool,
            embedder=None,
    ):
        """构建 embedder / 降级标记 / reranker 三件套；RAG 与图分支共用。

        ``embedder`` 允许传入已获取的客户端（如图分支与 LLM 并发获取的场景），
        未传入且需要时在此获取。
        """
        if need_embedder and embedder is None:
            embedder = await self._get_embedding_client()
        # 切换 embedding 模型后、该用户向量重建完成前，跳过向量检索。
        semantic_degraded = (
            await self._should_degrade_semantic() if need_embedder else False
        )
        if need_embedder and embedder is None:
            # embedding_model_id 未配置/查询失败：向量路不可用，显式标记降级，
            # 与「未降级但检索不到」区分开，避免静默丢掉语义召回。
            # 判定在 helper 内统一处理，Neo4j 与 RAG 两个分支行为一致
            logger.warning(
                "[ReadPipeLine] embedding client unavailable, "
                "vector search disabled for this query"
            )
            semantic_degraded = True
        reranker = None
        if enable_rerank:
            reranker = await self._get_rerank_client()
            if reranker is None:
                logger.warning(
                    "[ReadPipeLine] enable_rerank=True but rerank_model_id not configured, "
                    "falling back to score fusion"
                )
        return embedder, semantic_degraded, reranker

    async def _get_search_service(
            self,
            includes=None,
            need_embedder=True,
            need_llm=True,
            enable_rerank: bool = False
    ):
        if self.ctx.storage_type == StorageType.NEO4J:
            embedder = None
            if need_embedder and need_llm:
                embedder, llm = await asyncio.gather(
                    self._get_embedding_client(),
                    self._get_llm_client(),
                )
            else:
                llm = (await self._get_llm_client()) if need_llm else None

            embedder, semantic_degraded, reranker = await self._build_retrieval_deps(
                need_embedder, enable_rerank, embedder=embedder
            )

            return Neo4jSearchService(
                self.ctx,
                embedder=embedder,
                llm=llm,
                reranker=reranker,
                includes=includes,
                on_error=self._record_retrieval_error,
                semantic_degraded=semantic_degraded,
            )
        else:
            embedder, semantic_degraded, reranker = await self._build_retrieval_deps(
                need_embedder, enable_rerank
            )
            return RAGSearchService(
                self.ctx,
                embedder=embedder,
                reranker=reranker,
                on_error=self._record_retrieval_error,
                semantic_degraded=semantic_degraded,
            )

    async def _get_llm_client(self):
        """懒加载 LLM client：首次调用借短连接查 model API key，后续复用缓存。"""
        if self._llm_client is None:
            async with get_async_db_context() as db:
                self._llm_client = await self.get_llm_client_async(
                    db,
                    self.ctx.memory_config.llm_model_id,
                    tenant_id=self.ctx.memory_config.tenant_id
                )
        return self._llm_client

    async def _get_embedding_client(self):
        """懒加载 embedding client：首次调用借短连接查 model API key，后续复用缓存。

        未配置 embedding 模型或模型配置不可用时返回 None：调用方
        ``_build_retrieval_deps`` 会据此标记 semantic_degraded 并降级为
        纯全文检索。不能上抛——那会让「未配置向量模型」的空间整条读取失败。
        """
        if self._embedding_client is None:
            cfg = self.ctx.memory_config
            if not cfg.embedding_model_id:
                return None
            async with get_async_db_context() as db:
                try:
                    self._embedding_client = await self.get_embedding_client_async(
                        db,
                        cfg.embedding_model_id,
                        tenant_id=cfg.tenant_id
                    )
                except ValueError:
                    # 模型配置不存在/已停用：确定性不可用，降级而非阻断读取
                    logger.warning(
                        "[ReadPipeLine] embedding model unavailable: %s",
                        cfg.embedding_model_id,
                    )
                    return None
        return self._embedding_client

    async def _get_perceptual_llm_client(self, perceptual_type: int):
        cfg = self.ctx.memory_config
        if perceptual_type == 1:  # VISION
            if not cfg.vision_model_id:
                return None
            if self._vision_llm_client is None:
                async with get_async_db_context() as db:
                    self._vision_llm_client = await self.get_llm_client_async(
                        db, cfg.vision_model_id, tenant_id=cfg.tenant_id,
                    )
            return self._vision_llm_client
        elif perceptual_type == 2:  # AUDIO
            if not cfg.audio_model_id:
                return None
            if self._audio_llm_client is None:
                async with get_async_db_context() as db:
                    self._audio_llm_client = await self.get_llm_client_async(
                        db, cfg.audio_model_id, tenant_id=cfg.tenant_id,
                    )
            return self._audio_llm_client
        elif perceptual_type == 3:  # TEXT
            return await self._get_llm_client()
        else:
            return None

    async def _get_perceptual_model_view(self, perceptual_type: int) -> ModelInfo | None:
        """感知槽位对应的非解密模型视图（仅 provider / 模态门控，凭据在模型服务侧）。"""
        cfg = self.ctx.memory_config
        if perceptual_type == 1:  # VISION
            model_id = cfg.vision_model_id
        elif perceptual_type == 2:  # AUDIO
            model_id = cfg.audio_model_id
        elif perceptual_type == 3:  # TEXT
            model_id = cfg.llm_model_id
        else:
            return None
        if not model_id:
            return None
        async with get_async_db_context() as db:
            return await ModelConfigService.get_runtime_model_view_async(
                db, model_id, tenant_id=cfg.tenant_id
            )

    async def _get_rerank_client(self):
        """懒加载 rerank client，仅在 rerank_model_id 已配置时可用。

        Returns:
            RedBearRerank | None: 如果 rerank_model_id 未配置则返回 None
        """
        cfg = self.ctx.memory_config
        if cfg.rerank_model_id is None:
            return None
        if self._rerank_client is None:
            async with get_async_db_context() as db:
                self._rerank_client = await self.get_rerank_client_async(
                    db,
                    cfg.rerank_model_id,
                    tenant_id=cfg.tenant_id
                )
        return self._rerank_client

    async def _deep_read(
            self,
            query: str,
            history: list,
            limit: int,
            includes: list,
            skip_summary=False,
            enable_rerank: bool = False,
            include_metadata: bool = True,
    ) -> MemorySearchResult:
        self._ensure_run_started()
        search_service = await self._get_search_service(includes, enable_rerank=enable_rerank)
        memory_l0 = await self._load_profile(include_metadata)
        profile = project_profile_data(memory_l0)
        await self._emit_stage("profile_loaded", {
            "has_profile": profile_has_content(profile),
            "profile": profile,
        })
        questions = await QueryPreprocessor.split(
            query,
            history,
            memory_l0.content,
            await self._get_llm_client(),
            on_error=self._record_retrieval_error,
        )
        await self._emit_stage("query_split", {
            "count": len(questions),
            "questions": [str(question)[:100] for question in questions[:5]],
        })
        all_tasks = []
        for question in questions:
            all_tasks.append(_run_with_semaphore(search_service.hybrid_search(question, limit)))
            all_tasks.append(_run_with_semaphore(search_service.relation_search(question)))

        all_results = list(await asyncio.gather(*all_tasks, return_exceptions=True))

        hybrid_results = all_results[::2]
        relation_results = all_results[1::2]

        hybrid_search_res = _safe_merge_results(
            hybrid_results,
            "hybrid",
            on_error=self._record_retrieval_error,
        )
        relation_res = _safe_merge_results(
            relation_results,
            "relation",
            on_error=self._record_retrieval_error,
        )
        hybrid_search_res.memories.sort(key=lambda item: item.score, reverse=True)
        _attach_matched_queries(hybrid_search_res, hybrid_results)
        hybrid_execution_trace = _merge_execution_traces(
            hybrid_results,
            merged_count=len(hybrid_search_res.memories),
        )
        relation_res.relations = list(relation_res.relations)
        await self._emit_stage("hybrid_searched", {
            "hit_count": self._raw_memory_count(hybrid_results),
            "memory_count": len(hybrid_search_res.memories),
            "shown_count": min(3, len(hybrid_search_res.memories)),
            "items": project_memory_items(hybrid_search_res.memories, limit=3),
        })
        await self._emit_stage("relation_searched", {
            "hit_count": self._raw_relation_count(relation_results),
            "relation_count": len(relation_res.relations),
            "shown_count": min(3, len(relation_res.relations)),
            "items": project_relation_items(relation_res.relations, limit=3),
        })

        perceptual_memories = [
            m for m in hybrid_search_res.memories
            if m.source == Neo4jNodeType.PERCEPTUAL
        ]
        # 阶段事件展示的是命中的感知记忆总数，不能因解析失败或跳过解析而减少。
        perceptual_memory_count = len(perceptual_memories)
        if perceptual_memories:
            parse_tasks = []
            # 同一感知类型复用（壳, 非解密视图）；初始化失败时记为 None，统一降级使用原 summary。
            type_client_cache: dict[int, tuple[RedBearChatModel, ModelInfo] | None] = {}

            async def _get_clients_for_type(pt: int):
                if pt not in type_client_cache:
                    try:
                        llm = await self._get_perceptual_llm_client(pt)
                        view = (
                            await self._get_perceptual_model_view(pt)
                            if llm is not None else None
                        )
                        type_client_cache[pt] = (llm, view) if view is not None else None
                    except Exception:
                        logger.warning(
                            "[DeepRead] Unable to initialize perceptual model for type %s; using stored summary",
                            pt,
                            exc_info=True,
                        )
                        type_client_cache[pt] = None
                return type_client_cache[pt]

            for i, question in enumerate(questions):
                if i >= len(hybrid_results) or isinstance(hybrid_results[i], Exception):
                    continue
                sub_percep = [
                    m for m in hybrid_results[i].memories
                    if m.source == Neo4jNodeType.PERCEPTUAL
                ]
                if not sub_percep:
                    continue

                by_type: dict[int, list] = {}
                for mem in sub_percep:
                    # 源数据可能是整数或数字字符串，其他格式不参与感知解析。
                    raw_type = mem.data.get("perceptual_type", 0)
                    if isinstance(raw_type, int) and not isinstance(raw_type, bool):
                        pt = raw_type
                    elif isinstance(raw_type, str) and raw_type.strip().isdigit():
                        pt = int(raw_type.strip())
                    else:
                        logger.warning(
                            "[DeepRead] Invalid perceptual_type %r for memory %s; using stored summary",
                            raw_type,
                            mem.id,
                        )
                        continue
                    # 公开协议只允许感知类型 1、2、3，其他值保留原 summary 并对外投影为 null。
                    if pt not in {1, 2, 3}:
                        logger.warning(
                            "[DeepRead] Unsupported perceptual_type %r for memory %s; using stored summary",
                            raw_type,
                            mem.id,
                        )
                        continue
                    file_type = str(mem.data.get("file_type") or "").strip().lower()
                    # VISION 同时包含图片和视频，本期仅图片和文档执行面向查询的内容解析。
                    if (pt, file_type) not in {(1, "image"), (3, "document")}:
                        continue
                    if pt not in by_type:
                        by_type[pt] = []
                    by_type[pt].append(mem)

                for pt, mems in by_type.items():
                    clients = await _get_clients_for_type(pt)
                    if clients is None:
                        continue
                    llm, model_view = clients
                    parse_tasks.append(
                        search_service.resolve_perceptual_content(
                            question, mems, llm, model_view
                        )
                    )

            if parse_tasks:
                parse_results = await asyncio.gather(*parse_tasks, return_exceptions=True)
                for parse_res in parse_results:
                    if not isinstance(parse_res, Exception):
                        for mem in parse_res:
                            for existing in hybrid_search_res.memories:
                                if existing.id == mem.id:
                                    existing.content = mem.content
                                    # 公开纯文本独立保存，避免把内部 history-file-input 标签发给前端。
                                    display_content = mem.data.get("_perceptual_display_content")
                                    if display_content:
                                        existing.data["_perceptual_display_content"] = display_content
                                    break

        results = hybrid_search_res + relation_res
        merged_memory_count = len(results.memories)
        merged_relation_count = len(results.relations)
        results.memories.sort(key=lambda x: x.score, reverse=True)
        # 两个完成阶段复用同一份最终前 5 投影，保证条目、排名和分数完全一致。
        final_items = project_result_items(memory_l0, results, limit=5)
        perceptual_items = [
            item
            for item in final_items
            if item.get("memory_type") == "file" and item.get("source") == "Perceptual"
        ]

        if perceptual_memory_count > 0:
            await self._emit_stage("perceptual_processed", {
                "memory_count": perceptual_memory_count,
                "shown_count": len(perceptual_items),
                "items": perceptual_items,
            })

        await self._emit_stage("results_merged", {
            "memory_count": merged_memory_count,
            "relation_count": merged_relation_count,
        })

        await self._emit_stage("results_ranked", {
            "count": len(results.memories),
            "order": "score_desc",
        })
        generated_summary = None
        if not skip_summary:
            summary_outcome = await RetrievalSummaryProcessor.summary(
                query,
                results.content,
                memory_l0.content if memory_l0 else '',
                await self._get_llm_client(),
                on_error=self._record_retrieval_error,
            )
            results.content_str = summary_outcome.answer_text
            generated_summary = summary_outcome.generated_summary

        await self._emit_stage("context_prepared", {"memory_count": len(results.memories)})

        combined = memory_l0 + results
        combined.execution_trace = hybrid_execution_trace
        combined.generated_summary = generated_summary
        await self._emit_stage("result_ready", {
            "duration_ms": self._elapsed_ms() if hasattr(self, "_elapsed_ms") else 1,
            "total_count": len(combined.memories),
            "shown_count": len(final_items),
            "items": final_items,
        })

        return combined

    async def _normal_read(
            self, query: str,
            history: list,
            limit: int,
            includes=None,
            skip_summary=False,
            enable_rerank: bool = False,
            include_metadata: bool = True,
    ) -> MemorySearchResult:
        self._ensure_run_started()
        search_service = await self._get_search_service(includes, enable_rerank=enable_rerank)

        memory_l0 = await self._load_profile(include_metadata)
        profile = project_profile_data(memory_l0)
        await self._emit_stage("profile_loaded", {
            "has_profile": profile_has_content(profile),
            "profile": profile,
        })
        questions = await QueryPreprocessor.split(
            query,
            history,
            memory_l0.content,
            await self._get_llm_client(),
            on_error=self._record_retrieval_error,
        )
        await self._emit_stage("query_split", {
            "count": len(questions),
            "questions": [str(question)[:100] for question in questions[:5]],
        })
        all_results = list(await asyncio.gather(*(
            _run_with_semaphore(search_service.hybrid_search(question, limit)) for question in questions
        ), return_exceptions=True))
        results = _safe_merge_results(
            all_results,
            "normal",
            on_error=self._record_retrieval_error,
        )
        results.memories.sort(key=lambda x: x.score, reverse=True)
        _attach_matched_queries(results, all_results)
        results.execution_trace = _merge_execution_traces(
            all_results,
            merged_count=len(results.memories),
        )
        await self._emit_stage("hybrid_searched", {
            "hit_count": self._raw_memory_count(all_results),
            "memory_count": len(results.memories),
            "shown_count": min(3, len(results.memories)),
            "items": project_memory_items(results.memories, limit=3),
        })
        await self._emit_stage("results_merged", {
            "memory_count": len(results.memories),
            "relation_count": 0,
        })
        results.memories.sort(key=lambda x: x.score, reverse=True)
        await self._emit_stage("results_ranked", {
            "count": len(results.memories),
            "order": "score_desc",
        })
        generated_summary = None
        if not skip_summary:
            summary_outcome = await RetrievalSummaryProcessor.summary(
                query,
                results.content,
                memory_l0.content if memory_l0 else '',
                await self._get_llm_client(),
                on_error=self._record_retrieval_error,
            )
            results.content_str = summary_outcome.answer_text
            generated_summary = summary_outcome.generated_summary
        await self._emit_stage("context_prepared", {"memory_count": len(results.memories)})
        combined = memory_l0 + results
        combined.execution_trace = results.execution_trace
        combined.generated_summary = generated_summary
        items = project_result_items(memory_l0, results, limit=5)
        await self._emit_stage("result_ready", {
            "duration_ms": self._elapsed_ms() if hasattr(self, "_elapsed_ms") else 1,
            "total_count": len(combined.memories),
            "shown_count": len(items),
            "items": items,
        })
        return combined

    async def _express_read(
            self, query: str, limit: int, includes=None,
            include_metadata: bool = True,
    ) -> MemorySearchResult:
        """仅全文检索模式：不做 embedding、关系检索、query 拆分、摘要生成。"""
        if includes is None:
            includes = [
                MemoryNodeType.CHUNK,
                MemoryNodeType.STATEMENT,
                MemoryNodeType.EXTRACTED_ENTITY,
                MemoryNodeType.DIALOGUE,
            ]
        meta_task = asyncio.ensure_future(self._load_profile(include_metadata))
        search_service = await self._get_search_service(includes, need_embedder=False, need_llm=False)
        express_res = await search_service.keyword_search(
            query,
            limit,
            entity_limit=QUICK_SEARCH_ENTITY_LIMIT,
            apply_source_dedup=True
        )
        memory_l0 = await meta_task
        profile = project_profile_data(memory_l0)
        await self._emit_stage("profile_loaded", {
            "has_profile": profile_has_content(profile),
            "profile": profile,
        })
        combined = memory_l0 + express_res
        combined.execution_trace = express_res.execution_trace
        # __add__ 只合并 memories/relations/content_str，其余字段必须显式传递。
        combined.dedup_summary = express_res.dedup_summary
        return combined

    async def _quick_read(
            self,
            query: str,
            limit: int,
            includes=None,
            enable_rerank: bool = False,
            include_metadata: bool = True,
    ) -> MemorySearchResult:
        meta_task = asyncio.create_task(self._load_profile(include_metadata))
        search_service = await self._get_search_service(
            includes,
            need_llm=False,
            enable_rerank=enable_rerank
        )
        quick_res = await search_service.hybrid_search(
            query,
            limit,
            entity_limit=QUICK_SEARCH_ENTITY_LIMIT,
            apply_source_dedup=True
        )
        memory_l0 = await meta_task
        profile = project_profile_data(memory_l0)
        await self._emit_stage("profile_loaded", {
            "has_profile": profile_has_content(profile),
            "profile": profile,
        })
        combined = memory_l0 + quick_res
        combined.execution_trace = quick_res.execution_trace
        # __add__ 只合并 memories/relations/content_str，其余字段必须显式传递。
        combined.dedup_summary = quick_res.dedup_summary
        return combined

    async def _conv_history(self) -> MemorySearchResult:
        service = HistorySearchService(self.ctx)
        return await service.run()

    async def _user_meta(self) -> MemorySearchResult:
        service = MetaSearchService(self.ctx)
        return await service.run()

    async def _save_short_term(
            self,
            query: str,
            search_switch: SearchStrategy,
            result: MemorySearchResult,
    ) -> None:
        """将本次检索结果写入 memory_short_term 表。

        仅保存有效的检索结果（summary 不为空且非"信息不足"），
        失败不中断主流程。

        Args:
            query: 用户原始问题
            search_switch: 检索策略
            result: 检索结果（含 memories 和 content_str）
        """
        try:
            aimessages = result.content
            if not aimessages or "信息不足" in aimessages:
                logger.debug(
                    f"[ReadPipeLine] 跳过 short_term 写入: "
                    f"summary 为空或信息不足, end_user_id={self.ctx.end_user_id}"
                )
                return

            query_groups: dict[str, list[str]] = {}
            for memory in result.memories:
                if memory.content:
                    mem_query = memory.query or query
                    if mem_query not in query_groups:
                        query_groups[mem_query] = []
                    if memory.content not in query_groups[mem_query]:
                        query_groups[mem_query].append(memory.content)

            retrieved_content = [
                {q: contents} for q, contents in query_groups.items()
            ]

            async with get_async_db_context() as db:
                await ShortTermMemoryRepository.upsert_async(
                    db=db,
                    end_user_id=self.ctx.end_user_id,
                    messages=query,
                    aimessages=aimessages,
                    retrieved_content=retrieved_content,
                    search_switch=search_switch.value,
                )

            logger.info(
                f"[ReadPipeLine] short_term 写入成功: "
                f"end_user_id={self.ctx.end_user_id}, "
                f"queries={len(retrieved_content)}, "
                f"memories={len(result.memories)}"
            )
        except Exception as e:
            logger.warning(
                f"[ReadPipeLine] short_term 写入失败（不影响主流程）: {e}",
                exc_info=True,
            )
