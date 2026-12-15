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
import time
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, List, Optional, Tuple

from app.core.config import settings
from app.core.memory.exceptions import MemoryExtractionBusinessError

if TYPE_CHECKING:
    from datetime import datetime

    from app.schemas.memory_config_schema import MemoryConfig

from app.core.memory.models.graph_models import DialogueNode
from app.core.memory.utils.dialogue_id_utils import build_dialogue_id
from app.core.memory.utils.log.bear_logger import BearLogger
from app.core.utils.datetime_utils import (
    as_utc_aware,
    ensure_dialog_at,
    parse_iso_to_utc_naive,
)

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
    # Scene 边界判断分支硬上限（秒），超时按 BERT 失败继续当前 Scene。
    SCENE_BOUNDARY_TIMEOUT_SEC = 5

    def __init__(self, memory_config: "MemoryConfig", end_user_id: str, language: str = "zh"):
        self.memory_config = memory_config
        self.end_user_id = end_user_id
        self.language = language

        # 懒加载底层能力，首次使用时初始化
        self._embedder = None
        self._storage_service = None
        self._neo4j_connector = None
        # Embedding 调用阶段的首个降级错误，供任务层落库后上报；配置类错误不记录
        self._embedding_degraded_error: MemoryExtractionBusinessError | None = None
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

        正常返回 {"status": "success"|"dropped", "dialog_id": str | None}，
        并附带仅供任务层消费的私有键 ``_embedding_degraded_error``
        （Embedding 调用阶段的首个降级错误，未发生时为空）。
        关键失败不返回 failed 字典，而是向上抛出异常。finally 中执行 _cleanup。

        dispatch_at 为任务派发时刻的 UTC ISO 8601 字符串，用于 DialogueNode.created_at
        的时间来源降级（与 Normal Write 一致）：
        target_message.dialog_at → dispatch_at → 服务端当前时间（ensure_dialog_at 兜底）。
        """
        self._embedding_degraded_error = None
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
                        "_embedding_degraded_error": None,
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
                    emotion_backfilled = await self._backfill_statement_emotions_if_superseded(node)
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
                    "_embedding_degraded_error": self._embedding_degraded_error,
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

        try:
            score = await asyncio.wait_for(
                SceneContinuityBertClient().predict(
                    scene_context.history_user_messages,
                    scene_context.current_content,
                ),
                timeout=self.SCENE_BOUNDARY_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "[FastWrite] Scene boundary timed out, degrading: "
                "message_id=%s timeout=%ss end_user_id=%s",
                scene_context.current_message_id,
                self.SCENE_BOUNDARY_TIMEOUT_SEC,
                self.end_user_id,
            )
            return "BERT_FAILED_CONTINUE"
        except SceneContinuityError as exc:
            logger.warning(
                "[FastWrite] Scene continuity degraded: "
                "message_id=%s end_user_id=%s error=%s",
                scene_context.current_message_id,
                self.end_user_id,
                exc,
            )
            return "BERT_FAILED_CONTINUE"

        return (
            "CONTINUE"
            if score > self.memory_config.scene_threshold
            else "SHIFTED"
        )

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
        - 失败降级：Embedding 调用异常（含超时）记录 warning + 降级错误并返回 None，不重试；
          client 构造失败（模型被删/停用）只记 warning、不记录降级错误，与正写一致不告警。
        """
        if not text:
            return None

        # 配置不可用（模型被删/停用）属于确定性错误：与正写一致，只降级不告警，
        # 因此把 client 构造放在记录范围之外。
        if self._embedder is None:
            try:
                from app.core.memory.pipelines.base_pipeline import ModelClientMixin
                from app.db import get_db_context

                with get_db_context() as db:
                    self._embedder = ModelClientMixin.get_embedding_client(
                        db,
                        self.memory_config.embedding_model_id,
                        self.memory_config.tenant_id,
                    )
            except Exception as e:
                logger.warning(
                    "[FastWrite] embedding client unavailable, skip without alert: "
                    "end_user_id=%s, error=%s",
                    self.end_user_id,
                    e,
                )
                return None

        try:
            embeddings = await asyncio.wait_for(
                self._embedder.aembed_documents([text]),
                timeout=self.EMBED_TIMEOUT_SEC,
            )
            if not embeddings or not embeddings[0]:
                logger.warning(
                    "[FastWrite] embedding returned empty result, degrading to None: "
                    "text_len=%s, end_user_id=%s",
                    len(text),
                    self.end_user_id,
                )
                self._record_embedding_degraded(
                    ValueError("embedding result is empty")
                )
                return None
            return embeddings[0]
        except asyncio.TimeoutError as e:
            logger.warning(
                "[FastWrite] embedding timed out, degrading to None: text_len=%s, "
                "timeout=%ss, end_user_id=%s",
                len(text),
                self.EMBED_TIMEOUT_SEC,
                self.end_user_id,
            )
            self._record_embedding_degraded(e)
            return None
        except Exception as e:
            logger.warning(
                "[FastWrite] embedding failed, degrading to None: text_len=%s, "
                "end_user_id=%s, error=%s",
                len(text),
                self.end_user_id,
                e,
            )
            self._record_embedding_degraded(e)
            return None

    def _record_embedding_degraded(self, cause: Exception) -> None:
        """记录首个 Embedding 调用失败，供任务层在对话落库后上报。

        只保留首个错误；已有业务异常直接复用，避免重复包装。
        """
        if self._embedding_degraded_error is not None:
            return
        error = (
            cause
            if isinstance(cause, MemoryExtractionBusinessError)
            else MemoryExtractionBusinessError.embedding_generation_failed(cause)
        )
        error.with_model_name(
            getattr(self.memory_config, "embedding_model_name", None)
        )
        self._embedding_degraded_error = error

    async def _extract_emotion(self, text: str, message_id: str = ""):
        """Step 2 并行分支 — 复用回复链路缓存，未命中才调 BERT /v1/rerank。

        - memory_config.emotion_enabled 关闭时跳过情绪判断，DialogueNode 情绪保持为空。
        - 先按 message_id（= memory_messages.original_message_id = 回复链路的
          user_message_id）读情绪缓存，**读后即删**（GETDEL）：快写是唯一消费者，
          命中即复用 emotion + score 并跳过 BERT。
        - text 为空、或未配置（URL/API_KEY/MODEL 任一缺失）→ 直接返回 None，不发请求、不空等超时。
        - 已配置时才调用；总耗时受 FAST_WRITE_EMOTION_TOTAL_TIMEOUT_SECONDS 限制，超时/异常一律降级为 None，不重试。
        - 未命中时自己算出的结果**不回写缓存**（唯一消费者，回写无意义）。
        - 关键约束：服务故障绝不伪造 neutral；真实中性(emotion='neutral')
          与服务失败(emotion=None)必须可区分。
        """
        skip_reason = (
            "emotion_disabled" if not getattr(self.memory_config, "emotion_enabled", True)
            else "empty_text" if not text else None
        )
        if skip_reason:
            logger.debug(
                "[FastWrite] emotion skipped: reason=%s, mid=%s, end_user_id=%s",
                skip_reason,
                message_id,
                self.end_user_id,
            )
            return None
        # 先读回复链路写入的缓存（读后即删）：命中则跳过 BERT
        if message_id:
            from app.core.memory.emotion.emotion_cache import take_cached_emotion

            cached = await take_cached_emotion(message_id)
            if cached is not None:
                logger.info(
                    "[FastWrite] emotion cache hit, skip BERT: mid=%s, end_user_id=%s",
                    message_id,
                    self.end_user_id,
                )
                return cached
        # 开关已启用但服务参数不全时，说明无法判断情绪；只记录缺失的字段名。
        missing_settings = [
            name for name in (
                "BERT_URL",
                "FAST_WRITE_EMOTION_API_KEY",
                "FAST_WRITE_EMOTION_MODEL",
            ) if not getattr(settings, name)
        ]
        if missing_settings:
            logger.warning(
                "[FastWrite] emotion enabled but BERT unconfigured: "
                "config_id=%s, missing=%s, end_user_id=%s",
                self.memory_config.config_id,
                ",".join(missing_settings),
                self.end_user_id,
            )
            return None
        try:
            from app.services.fast_write_emotion_client import predict as _predict_emotion
            started_at = time.perf_counter()
            return await asyncio.wait_for(
                _predict_emotion(text),
                timeout=self.EMOTION_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "[FastWrite] emotion timed out, degrading to None: text_len=%s, "
                "elapsed=%.3fs, timeout=%ss, end_user_id=%s",
                len(text),
                time.perf_counter() - started_at,
                self.EMOTION_TIMEOUT_SEC,
                self.end_user_id,
            )
            return None
        except Exception as e:
            logger.warning(
                "[FastWrite] emotion failed, degrading to None: text_len=%s, "
                "end_user_id=%s, error=%s",
                len(text),
                self.end_user_id,
                e,
            )
            return None

    def _build_dialogue_node(
        self,
        content: str,
        embedding: Optional[List[float]],
        conversation_id: str,
        message_seq: int,
        source: str,
        created_at: "datetime",
        emotion_result=None,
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
        - emotion/emotion_score 来自并行 BERT 分支（emotion_result）；失败/超时时为 None。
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
            emotion_score=emotion_result.emotion_score if emotion_result else None,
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
                # 主数据已提交、仅 outbox 入队失败时，仍需让任务层拿到降级错误，
                # 否则会出现“对话已落库但没有 Embedding 告警”的缺口。
                from app.core.memory.storage.outbox.exceptions import OutboxEnqueueError

                if isinstance(e, OutboxEnqueueError):
                    e.embedding_degraded_error = getattr(
                        self, "_embedding_degraded_error", None
                    )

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
        """Step 3 — 握手补写（快写侧）：正写已先落库时，把本次 BERT 情绪补到该 Dialogue 下的 user Statement。

        只在 ``memory_config.emotion_enabled`` 开启（与正写 Step 3.4 同一开关），且
        ``should_backfill_on_fast_side`` 成立（写入前节点为 normal、当时无情绪、本次情绪成对非空）时执行。
        补写失败只打 warning，不影响快写结果。

        Args:
            node: 本次写入的 DialogueNode。

        Returns:
            实际补写的 Statement 数。
        """
        if not getattr(self.memory_config, "emotion_enabled", False):
            return 0
        try:
            from app.core.memory.emotion import emotion_inheritance

            if not emotion_inheritance.should_backfill_on_fast_side(
                self._last_dialogue_write_state, node.emotion, node.emotion_score
            ):
                return 0
            from app.repositories.neo4j.neo4j_connector import Neo4jConnector

            if self._neo4j_connector is None:
                self._neo4j_connector = Neo4jConnector()
            return await emotion_inheritance.backfill_statement_emotions(
                self._neo4j_connector,
                end_user_id=self.end_user_id,
                dialogue_id=node.id,
                emotion=node.emotion,
                emotion_score=node.emotion_score,
                source=emotion_inheritance.BACKFILL_SOURCE_FAST_SIDE,
            )
        except Exception as exc:
            logger.warning(
                "[FastWrite] statement emotion backfill failed: dialogue_id=%s, end_user_id=%s, error=%s",
                node.id,
                self.end_user_id,
                type(exc).__name__,
            )
            return 0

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
