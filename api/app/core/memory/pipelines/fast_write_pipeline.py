"""
FastWritePipeline — 快速写入流水线

三步流水线：清洗 → Embedding → 写入 :Dialogue 节点。

- 不继承、不复用 WritePipeline 编排代码，避免耦合。
- embedder 懒加载；每次任务独占一个 Neo4j write-only storage service。
- 产品语义约束：1 条 user message → 1 个 DialogueNode，不切块、不截断。
- 关键失败向上抛出异常（不降级为业务 failed 结果），finally 中 _cleanup。
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Mapping
from time import perf_counter
from typing import TYPE_CHECKING, List, Optional, Tuple

from app.core.config import settings

if TYPE_CHECKING:
    from datetime import datetime

    from app.schemas.memory_config_schema import MemoryConfig
    from redbear_model.emotion.contracts import EmotionDecision, FastWriteEmotionResult

from app.core.memory.models.graph_models import DialogueNode
from app.core.memory.utils.dialogue_id_utils import build_dialogue_id
from app.core.memory.utils.log.bear_logger import BearLogger
from app.core.utils.datetime_utils import ensure_dialog_at, parse_iso_to_utc_naive
from redbear_model.errors import RemoteInvokeCancelledError

logger = logging.getLogger(__name__)
# 与 WritePipeline 共用同一个结构化步骤日志器（同名 logger，输出风格一致）
bear = BearLogger("memory.pipeline")

# 纯标点/空白匹配（中英文标点 + 空白）。fullmatch 命中即视为无有效内容。
_PUNCT_PATTERN = re.compile(
    r'''^[\s.,!?;:'"()\[\]{}。，！？；：''""（）【】《》…—-]+$'''
)


def _is_punct_only(text: str) -> bool:
    """判断字符串是否仅由标点/空白构成。"""
    return bool(_PUNCT_PATTERN.fullmatch(text))


class FastWritePipeline:
    """快速写入三步流水线编排器。"""

    CONTENT_WARN_THRESHOLD = 8_000   # 超长告警阈值（不阻止写入）
    NEO4J_MERGE_MAX_RETRY = 3
    # Embedding 单步硬上限（秒）。底层 LangChain client 自带 max_retries * timeout，
    # 导致 worker 被 SIGKILL 而非降级。此处用 asyncio.wait_for 兜底，超时即降级为 None。
    EMBED_TIMEOUT_SEC = 15
    # 快写情绪分支的总耗时上限（秒），与 HTTPX 网络阶段超时分别配置。
    EMOTION_TIMEOUT_SEC = settings.FAST_WRITE_EMOTION_TOTAL_TIMEOUT_SECONDS
    SCENE_BOUNDARY_TIMEOUT_SEC = settings.FAST_WRITE_SCENE_TOTAL_TIMEOUT_SECONDS

    def __init__(self, memory_config: "MemoryConfig", end_user_id: str, language: str = "zh"):
        self.memory_config = memory_config
        self.end_user_id = end_user_id
        self.language = language

        # 懒加载底层能力，首次使用时初始化
        self._embedder = None
        self._storage_service = None
        self._neo4j_connector = None
        # 最近一次 _persist 时 Dialogue 的写入前状态（DialogueWriteState），供握手补写判定
        self._last_dialogue_write_state = None

    async def run(
        self,
        target_message: dict,
        conversation_id: str = "",
        message_seq: int = 0,
        source: str = "",
        dispatch_at: str = "",
        scene_context=None,
    ) -> dict:
        """驱动三步流水线。

        用 BearLogger 输出与 WritePipeline 一致的结构化步骤日志：pipeline 起止用
        ═══ 分隔线，每步完成输出 ``▶ [i/3] 分类：描述 ── ✔ 秒数`` 一行；步骤/流水线
        失败由 BearLogger 记 ✘ 行并向上抛出（堆栈由 Celery 任务层 logger.exception 兜底）。

        正常返回 {"status": "success"|"dropped", "dialog_id": str | None}。
        关键失败不返回 failed 字典，而是向上抛出异常。finally 中执行 _cleanup。

        dispatch_at 为任务派发时刻的 UTC ISO 8601 字符串，用于 DialogueNode.created_at
        的时间来源降级（与 Normal Write 一致）：
        target_message.dialog_at → dispatch_at → 服务端当前时间（ensure_dialog_at 兜底）。
        """
        async with bear.pipeline(
            "FastWritePipeline",
            mode="快速写入",
            end_user_id=self.end_user_id,
            conv=conversation_id or "-",
            seq=message_seq,
            source=source or "-",
        ):
            try:
                # Step 1/3 — 轻量清洗
                async with bear.step(1, 3, "清洗", "轻量清洗") as s:
                    content = target_message.get("content", "") if target_message else ""
                    cleaned, drop_reason = self._clean(content)
                    s.metadata(
                        text_len=len(cleaned),
                        dropped=bool(drop_reason),
                        reason=drop_reason or "-",
                    )
                if drop_reason:
                    scene_decision = None
                    if scene_context is not None:
                        scene_decision = (
                            scene_context.direct_decision
                            if scene_context.direct_decision is not None
                            else "CONTINUE"
                        )
                    return {
                        "status": "dropped",
                        "reason": drop_reason,
                        "dialog_id": None,
                        "scene_decision": scene_decision,
                    }

                # Step 2/3 — Embedding + 情绪 + 必要的 Scene BERT 并行
                async with bear.step(2, 3, "并行处理", "Embedding + 情绪 + Scene") as s:
                    embedding, emotion_result, scene_decision = await asyncio.gather(
                        self._embed(cleaned),
                        self._extract_emotion(
                            cleaned,
                            message_id=str(
                                (target_message or {}).get("original_message_id") or ""
                            ),
                        ),
                        self._predict_scene_boundary(scene_context),
                    )
                    s.metadata(
                        has_embedding=embedding is not None,
                        has_emotion=emotion_result is not None,
                        scene_decision=scene_decision or "-",
                    )

                # 时间来源降级：dialog_at → dispatch_at → 当前时间（ensure_dialog_at 兜底）
                # LocalDateTime，而不是带时区的 DateTime。
                created_at = parse_iso_to_utc_naive(
                    ensure_dialog_at(target_message.get("dialog_at") or dispatch_at)
                )


                # Step 3/3 — 构造并写入 DialogueNode
                async with bear.step(3, 3, "存储", "写入 Dialogue") as s:
                    node = self._build_dialogue_node(
                        content=cleaned,
                        embedding=embedding,
                        conversation_id=conversation_id,
                        message_seq=message_seq,
                        source=source,
                        created_at=created_at,
                        emotion_result=emotion_result,
                    )
                    dialog_id = await self._persist(node)
                    try:
                        emotion_backfilled = await self._backfill_statement_emotions_if_superseded(node)
                    except RemoteInvokeCancelledError:
                        raise
                    except Exception as e:
                        logger.warning(
                            "[FastWrite] statement emotion backfill failed "
                            "(dialogue persisted): dialogue_id=%s, end_user_id=%s, "
                            "error_type=%s",
                            dialog_id,
                            self.end_user_id,
                            type(e).__name__,
                        )
                        emotion_backfilled = 0
                    activity_saved = await self._project_fast_dialogue_activity(
                        dialog_id
                    )
                    s.metadata(
                        dialog_id=dialog_id,
                        emotion_backfilled=emotion_backfilled,
                        activity_saved=activity_saved,
                    )

                return {
                    "status": "success",
                    "dialog_id": dialog_id,
                    "scene_decision": scene_decision,
                }
            finally:
                await self._cleanup()

    # ──────────────────────────────────────────────

    async def _predict_scene_boundary(self, scene_context):
        """Step 2 并行分支 — 优先复用同步规则结果，必要时调用 BERT 判断场景连续性。"""
        if scene_context is None:
            return None
        if scene_context.direct_decision is not None:
            return scene_context.direct_decision

        from app.core.memory.scene.scene_continuity_bert_client import (
            SceneContinuityBertClient,
            SceneContinuityError,
        )

        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.SCENE_BOUNDARY_TIMEOUT_SEC
        # BERT 不再单独切一段预算：它由客户端自己的 SCENE_CONTINUITY_TIMEOUT_SECONDS
        # 约束（超时时客户端抛 SceneContinuityError），这里的 deadline 只是整个
        # 分支的兜底上限。把 BERT 超时交给它自己的客户端变量，避免两个变量
        # 约束同一次调用、改了一个看似无效。
        # 不写「BERT 成功但答案迟到」的分支：timeout_at 到期时会抛 TimeoutError
        # 并中断 async with，能走到 else 就意味着未超时，那个分支只在 body 完全不
        # await 时才可达（真实 BERT 必然 await HTTP），属于死代码。
        try:
            async with asyncio.timeout_at(deadline):
                score = await SceneContinuityBertClient().predict(
                    scene_context.history_user_messages, scene_context.current_content
                )
        except (TimeoutError, SceneContinuityError) as exc:
            logger.warning(
                "[FastWrite] Scene BERT failed: memory_message_id=%s error_type=%s",
                scene_context.current_message_id, type(exc).__name__,
            )
        else:
            return "CONTINUE" if score > self.memory_config.scene_threshold else "SHIFTED"

        from app.core.memory.scene.scene_llm_fallback import predict_with_llm

        llm_deadline = min(deadline, loop.time() + settings.FAST_WRITE_SCENE_LLM_TIMEOUT_SECONDS)
        try:
            return await predict_with_llm(scene_context, self.memory_config, llm_deadline)
        except Exception as exc:
            logger.warning(
                "[FastWrite] Scene LLM fallback failed: memory_message_id=%s error_type=%s",
                scene_context.current_message_id, type(exc).__name__,
            )
            # 不沿用 BERT_FAILED_CONTINUE：BERT 失败只是起因，真正没给出可用答案的
            # 是兜底。两个值并存：旧值仍由历史数据和 memory-jobs（尚无兜底）产出。
            return "LLM_FALLBACK_FAILED_CONTINUE"

    # 以下为本任务范围外的方法占位，后续任务填充实现
    # ──────────────────────────────────────────────

    def _clean(self, content: str) -> Tuple[str, Optional[str]]:
        """Step 1 — 轻量清洗（纯规则）。

        返回 (cleaned_content, drop_reason)。drop_reason 非空表示应丢弃。

        规则：
        - content 为空 → ("", "empty")
        - strip 后为空或纯标点 → ("", "punct_only")
        - langid 语言检测，命中 "zh"/"en" 时更新 self.language，否则保留默认
        - 超长（> CONTENT_WARN_THRESHOLD）→ 告警日志，但不截断、不丢弃
        - 正常 → (cleaned, None)
        """
        if not content:
            return "", "empty"

        cleaned = content.strip()
        if not cleaned or _is_punct_only(cleaned):
            return "", "punct_only"

        import langid

        detected = langid.classify(cleaned)[0]
        self.language = detected if detected in ("zh", "en") else self.language

        if len(cleaned) > self.CONTENT_WARN_THRESHOLD:
            logger.warning(
                "[FastWrite] content exceeds warn threshold: text_len=%s, threshold=%s, "
                "end_user_id=%s (not truncated)",
                len(cleaned),
                self.CONTENT_WARN_THRESHOLD,
                self.end_user_id,
            )

        return cleaned, None

    async def _embed(self, text: str) -> Optional[List[float]]:
        """Step 2 — Embedding。

        - text 为空 → 返回 None。
        - 懒加载 embedder：与正路径 WritePipeline 一致，通过 ModelClientMixin.get_embedding_client
          用 memory_config.embedding_model_id / tenant_id 构造，保证向量空间一致。
        - 完整文本作为 document 单次 aembed_documents（超过 5000 字符由向量化壳截断）。
        - 硬上限 EMBED_TIMEOUT_SEC：底层 client 的 max_retries * timeout 可能突破 celery
          任务超时；用 asyncio.wait_for 兜底，超时即视为失败降级。
        - 失败降级：任何异常（含超时）记录 warning 日志（含 text_len）并返回 None，不重试。
        """
        if not text:
            return None

        try:
            if self._embedder is None:
                from app.core.memory.pipelines.base_pipeline import ModelClientMixin
                from app.db import get_db_context

                with get_db_context() as db:
                    self._embedder = ModelClientMixin.get_embedding_client(
                        db,
                        self.memory_config.embedding_model_id,
                        self.memory_config.tenant_id,
                    )

            embeddings = await asyncio.wait_for(
                self._embedder.aembed_documents([text]),
                timeout=self.EMBED_TIMEOUT_SEC,
            )
            return embeddings[0] if embeddings else None
        except asyncio.TimeoutError:
            logger.warning(
                "[FastWrite] embedding timed out, degrading to None: text_len=%s, "
                "timeout=%ss, end_user_id=%s",
                len(text),
                self.EMBED_TIMEOUT_SEC,
                self.end_user_id,
            )
            return None
        except Exception as e:
            logger.warning(
                "[FastWrite] embedding failed, degrading to None: text_len=%s, "
                "end_user_id=%s, error=%s",
                len(text),
                self.end_user_id,
                e,
            )
            return None

    async def _extract_emotion(
        self, text: str, message_id: str = "",
    ) -> FastWriteEmotionResult | None:
        """Step 2 并行分支，优先复用回复链路的情绪识别结果。

        - 情绪开关关闭或文本为空白时直接返回 ``None``。
        - 快写用 ``memory_messages.original_message_id``（回复侧的 ``user_message_id``）消费缓存。
          缓存读后即删，优先使用 ``GETDEL``。命中时直接复用分类和分数。
        - 缓存未命中时调用 GPUStack。URL、API Key 或模型名缺失时直接返回 ``None``。
        - GPUStack 超时、不可用或返回无效时，使用当前记忆配置的 LLM 兜底。
          GPUStack 和 LLM 共用 ``FAST_WRITE_EMOTION_TOTAL_TIMEOUT_SECONDS`` 配置的预算。
        - 快写自行识别的结果仅用于本次写入。识别失败返回 ``None``，客观中性的编码为 ``neutral``。
        """
        skip_reason = (
            "emotion_disabled" if not self.memory_config.emotion_enabled
            else "empty_text" if not text.strip() else None
        )
        if skip_reason:
            logger.debug(
                "[FastWrite] emotion skipped: reason=%s, mid=%s, end_user_id=%s",
                skip_reason,
                message_id,
                self.end_user_id,
            )
            return None
        if message_id:
            from app.core.memory.emotion.emotion_cache import take_cached_emotion

            cached = await take_cached_emotion(message_id)
            if cached is not None:
                logger.info(
                    "[FastWrite] emotion cache hit: mid=%s, end_user_id=%s",
                    message_id,
                    self.end_user_id,
                )
                return cached

        from app.core.memory.emotion.emotion_resolver import detect_emotion

        started_at = perf_counter()
        try:
            result = await detect_emotion(text, self.EMOTION_TIMEOUT_SEC, fallback=self._classify_with_llm)
        except RemoteInvokeCancelledError:
            raise
        except Exception as e:
            logger.warning(
                "[FastWrite] emotion detection failed: mid=%s, end_user_id=%s, "
                "config_id=%s, error_type=%s",
                message_id,
                self.end_user_id,
                self.memory_config.config_id,
                type(e).__name__,
            )
            return None
        if result is None:
            logger.warning(
                "[FastWrite] emotion unclassified: mid=%s, end_user_id=%s, "
                "config_id=%s, text_len=%s, elapsed=%.3fs, timeout=%ss",
                message_id,
                self.end_user_id,
                self.memory_config.config_id,
                len(text),
                perf_counter() - started_at,
                self.EMOTION_TIMEOUT_SEC,
            )
        return result

    async def _classify_with_llm(
        self, messages: list[tuple[str, str]], schema: type[EmotionDecision],
    ) -> EmotionDecision:
        from app.core.memory.pipelines.base_pipeline import ModelClientMixin
        from app.db import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            model = await ModelClientMixin.get_llm_client_async(
                db, self.memory_config.llm_model_id, self.memory_config.tenant_id,
            )
        return await model.call_structured(messages, schema)

    def _build_dialogue_node(
        self,
        content: str,
        embedding: Optional[List[float]],
        conversation_id: str,
        message_seq: int,
        source: str,
        created_at: "datetime",
        emotion_result: FastWriteEmotionResult | None = None,
    ) -> DialogueNode:
        """Step 3 — 构造 DialogueNode。

        - 确定性 id：build_dialogue_id（会话/无会话两种模板），保证幂等 MERGE。
        - 随机 ref_id / run_id：uuid.uuid4().hex（与正路径一致）。
        - content 为完整原文（不切块、不截断，即使超过告警阈值）。
        - dialog_embedding 可为 None。
        - config_id 取自 memory_config.config_id（UUID → str）。
        - created_at 为消息真实发生时间（dialog_at → dispatch_at → 当前时间降级结果），
          不再使用 worker 执行时刻，保证可回溯。
        - 固定属性：write_mode="fast"。
        - emotion 和 emotion_score 分别保存叶子编码和二级分类置信度。
        """
        dialog_id = build_dialogue_id(
            conversation_id, message_seq, source, self.end_user_id
        )
        return DialogueNode(
            id=dialog_id,
            name=dialog_id,
            ref_id=uuid.uuid4().hex,
            end_user_id=self.end_user_id,
            run_id=uuid.uuid4().hex,
            created_at=created_at,
            content=content,
            dialog_embedding=embedding,
            config_id=str(self.memory_config.config_id),
            write_mode="fast",
            emotion=emotion_result.emotion if emotion_result else None,
            emotion_score=emotion_result.score if emotion_result else None,
        )

    async def _init_storage_service(self) -> None:
        """创建当前 fast write 独占的 Neo4j write-only storage service。"""
        if self._storage_service is not None:
            return
        from app.core.memory.storage.service import MemoryStorageService
        self._storage_service = await MemoryStorageService.create_graph_write_only()

    async def _persist(self, dialog_node: DialogueNode) -> str:
        """Step 3 — 通过 storage service 写入 Dialogue 到 Neo4j 并入 outbox。

        - 使用当前任务独占的 write-only MemoryStorageService.save_memory_graph，
          复用 Normal Write 的 WriteRouter → graph_writer → enqueue_events 链路。
        - Neo4j 提交成功后自动 enqueue outbox Dialogue upsert 事件，
          由 Beat + memory_projection worker 自动投影到 ES。
        - 竞态守卫在 DIALOGUE_NODE_SAVE Cypher 层：normal 覆盖 fast，
          迟到 fast 不降级 normal（write_mode="fast" 触发 canWrite=[] 跳过内容写入）；
          但若 normal 节点尚无情绪，迟到 fast 仍会成对补写 emotion / emotion_score
          （只补空、不覆盖），ES 由本次 outbox 事件回读 Neo4j 同步。
        - 握手补写：Cypher 在节点写锁内返回写入前状态 prev_*，记录到
          ``self._last_dialogue_write_state``；迟到 fast 遇到 normal 节点时，由
          ``_backfill_statement_emotions_if_superseded`` 再补该 Dialogue 下的 user Statement 情绪。
        - 死锁重试：与 WritePipeline._is_deadlock 一致的宽松判定——异常消息中
          包含 "deadlock"（大小写不敏感）即视为死锁，最多重试
          NEO4J_MERGE_MAX_RETRY 次，退避 0.1*(attempt+1) 秒。
        - 快速失败：非死锁异常首次即抛出，不重试。
        - outbox enqueue 失败时抛 OutboxEnqueueError(primary_committed=True)，
          与 Normal Write 一致，由上游补偿。
        """
        from app.core.memory.storage.enums import MemoryNodeType
        from app.core.memory.storage.models import MemoryGraphWriteCommand

        await self._init_storage_service()

        command = MemoryGraphWriteCommand(dialogue_nodes=[dialog_node])

        self._last_dialogue_write_state = None
        for attempt in range(self.NEO4J_MERGE_MAX_RETRY):
            try:
                result = await self._storage_service.save_memory_graph(command)
                dialogue_ids = result.node_ids.get(MemoryNodeType.DIALOGUE, [])
                if not dialogue_ids:
                    raise RuntimeError(
                        "expected one dialogue UUID, got none"
                    )
                states = getattr(result, "dialogue_states", None)
                if isinstance(states, Mapping):
                    self._last_dialogue_write_state = states.get(dialog_node.id)
                logger.info(
                    "[FastWrite] persisted: dialog_id=%s, end_user_id=%s, "
                    "has_embedding=%s, attempt=%s",
                    dialog_node.id,
                    self.end_user_id,
                    dialog_node.dialog_embedding is not None,
                    attempt + 1,
                )
                return dialogue_ids[0]
            except Exception as e:
                is_deadlock = "deadlock" in str(e).lower()
                has_next_attempt = attempt < self.NEO4J_MERGE_MAX_RETRY - 1
                if not is_deadlock or not has_next_attempt:
                    raise
                logger.warning(
                    "[FastWrite] neo4j deadlock detected, retrying: attempt=%s/%s, "
                    "end_user_id=%s, dialog_id=%s",
                    attempt + 1,
                    self.NEO4J_MERGE_MAX_RETRY,
                    self.end_user_id,
                    dialog_node.id,
                )
                await asyncio.sleep(0.1 * (attempt + 1))

    async def _backfill_statement_emotions_if_superseded(self, node: DialogueNode) -> int:
        """Apply late classification or resume a pending projection after redelivery."""
        if not self.memory_config.emotion_enabled:
            return 0

        from app.core.memory.emotion import emotion_inheritance
        from app.repositories.neo4j.neo4j_connector import Neo4jConnector

        state = self._last_dialogue_write_state
        if state is None or state.prev_write_mode != emotion_inheritance.NORMAL_WRITE_MODE:
            return 0
        emotion, score = node.emotion, node.emotion_score
        previously_classified = state.prev_emotion is not None and state.prev_emotion_score is not None
        project_only = previously_classified
        if previously_classified:
            # Redelivery reuses the committed decision and only resumes the
            # projections Neo4j already marked; it never rewrites Statement emotion.
            emotion, score = state.prev_emotion, state.prev_emotion_score
        elif not emotion_inheritance.should_backfill_on_fast_side(state, emotion, score):
            return 0
        if self._neo4j_connector is None:
            self._neo4j_connector = Neo4jConnector()
        return await emotion_inheritance.backfill_statement_emotions(
            self._neo4j_connector,
            end_user_id=self.end_user_id,
            dialogue_id=node.id,
            emotion=emotion,
            emotion_score=score,
            source=emotion_inheritance.BACKFILL_SOURCE_FAST_SIDE,
            project_only=project_only,
        )

    async def _project_fast_dialogue_activity(self, dialogue_id: str) -> bool:
        """回查一次 Neo4j 权威快照，并尽力投影 Fast 活动到 PG。"""
        try:
            from app.repositories.neo4j.dialog_repository import DialogRepository
            from app.repositories.neo4j.neo4j_connector import Neo4jConnector
            from app.services.memory_display_record_service import (
                MemoryDisplayRecordService,
            )

            if self._neo4j_connector is None:
                self._neo4j_connector = Neo4jConnector()
            snapshot = await DialogRepository(
                self._neo4j_connector
            ).get_dialogue_activity_snapshot(
                dialogue_id=dialogue_id,
                end_user_id=self.end_user_id,
            )
            if (
                snapshot is None
                or snapshot.id != dialogue_id
                or snapshot.write_mode != "fast"
                or not snapshot.content.strip()
            ):
                logger.info(
                    "[FastWrite] skip activity projection: dialogue_id=%s, "
                    "end_user_id=%s, snapshot_mode=%s",
                    dialogue_id,
                    self.end_user_id,
                    snapshot.write_mode if snapshot is not None else None,
                )
                return False

            return await MemoryDisplayRecordService.save_fast_dialogue(
                end_user_id=self.end_user_id,
                dialogue_id=snapshot.id,
                content=snapshot.content,
                occurred_at=snapshot.created_at,
                workspace_id=self.memory_config.workspace_id,
            )
        except Exception as exc:
            logger.warning(
                "[FastWrite] activity projection failed (Neo4j result retained): "
                "dialogue_id=%s, end_user_id=%s, error=%s",
                dialogue_id,
                self.end_user_id,
                exc,
                exc_info=True,
            )
            return False

    async def _cleanup(self) -> None:
        """关闭当前 fast write 独占的 storage service 及快照查询连接。"""
        if self._storage_service is not None:
            try:
                await self._storage_service.close()
            except Exception as e:
                logger.warning(
                    "[FastWrite] failed to close storage service: "
                    "end_user_id=%s, error=%s",
                    self.end_user_id,
                    e,
                )
            finally:
                self._storage_service = None

        if self._neo4j_connector is not None:
            try:
                await self._neo4j_connector.close()
            except Exception as e:
                logger.warning(
                    "[FastWrite] failed to close snapshot connector: "
                    "end_user_id=%s, error=%s",
                    self.end_user_id,
                    e,
                )
            finally:
                self._neo4j_connector = None
