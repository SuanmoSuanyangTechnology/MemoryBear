"""基于分享链接的聊天服务"""
import asyncio
import json
import time
import uuid
from contextlib import aclosing
from types import SimpleNamespace
from typing import Optional, Dict, Any, AsyncGenerator, Annotated, List
from datetime import datetime, timezone

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.agent.langchain_agent import LangChainAgent
from app.core.utils.datetime_utils import parse_timestamp_to_utc_naive, utcnow_naive
from app.core.logging_config import get_business_logger
from app.core.exceptions import BusinessException
from app.core.error_codes import BizCode
from app.core.model_failure import model_failure_fields
from app.integrations.model.errors import ModelInvokeFailedError
from error_core.envelope import error_frame
from app.core.usage_context import bind_usage
from app.db import get_db, get_async_db_context, end_read_transaction
from app.integrations.knowledge.contracts import KnowledgeRetrievalSource
from app.models import (
    App,
    MultiAgentConfig, AgentConfig, WorkflowConfig,
    Modality, ModelFeature, AgentExecution, Message, Conversation)
from app.repositories.agent_execution_repository import AgentExecutionRepository
from app.repositories.tool_repository import ToolRepository
from app.schemas import DraftRunRequest
from app.schemas.app_schema import FileInput, FileType, TransferMethod
from app.schemas.prompt_schema import render_prompt_message, PromptMessageRole
from app.services.annotation_service import AnnotationService
from app.models.annotation_model import HitLogSource
from app.services.conversation_service import ConversationService
from app.services.context_engine_manager import ContextEngineManager
from app.core.config import settings
from app.services.draft_run_service import AgentRunService, build_uploaded_images_manifest
from app.services.model_service import ModelApiKeyService, ModelConfigService
from app.services.multi_agent_orchestrator import MultiAgentOrchestrator
from app.services.multimodal_service import (
    MultimodalService,
    deserialize_file_reference,
    sanitize_processed_files_for_history,
    serialize_file_reference,
)
from app.services.workflow_service import WorkflowService
from app.models.file_metadata_model import FileMetadata
from app.services.tool_orchestrator import ToolOrchestrator
from app.services.context_assembler import (
    ContextEvidence,
    append_external_context_rule,
)
from app.core.memory.emotion.emotion_resolver import (
    apply_detection as apply_emotion_detection,
    start_detection as start_emotion_detection,
)
from app.core.memory.retrieval_trace.message_trace import (
    MessageTrace,
    merge_memory_trace,
    strip_memory_trace_transients,
)
from app.core.memory.retrieval_trace.stage_events import capture_memory_stage_stream, memory_stage_capture
from app.core.memory.retrieval_trace.tool_steps import (
    ToolStepCollector,
    apply_agent_event,
    apply_reasoning_event,
    apply_text_event,
    apply_tool_event,
    merge_tool_steps,
)

logger = get_business_logger()

# Tool-call events whose payload carries (or gains) an ordering `seq`. Shared by
# the Agent loop and the cluster forwarder so a future event name is added once.
_TOOL_EVENT_NAMES = frozenset({"tool_start", "tool_end", "tool_error"})
# Supervisor→sub-agent dispatch events. They take a `seq` too, because the
# supervisor narrates → dispatches an agent → narrates again, and the agent card
# has to sit between those two paragraphs.
_AGENT_STEP_EVENTS = frozenset({"agent_dispatch", "agent_complete"})


class StreamConcurrencyGate:
    """多 Agent 流式请求并发闸门（基于 asyncio.Semaphore）；limit<=0 表示不限制。

    多 Agent 流式请求在准备阶段会同时持有共享 session 的连接并另开独立连接，
    单请求的连接峰值 > 1。高并发下"持有一个、再申请一个"会让连接池互相等待直到
    QueuePool 超时。闸门把同时进行的请求数限制在池可承载的范围内，超出的排队，
    排队期间不占用 DB 连接（session 在首次使用前不会取连接）。

    用法：acquire() 返回 True 后必须在 finally 里 release()；返回 False 表示排队超时，
    此时不能 release()。
    """

    def __init__(self, name: str, limit: int, queue_timeout: float) -> None:
        self.name = name
        self.limit = max(0, int(limit))
        self.queue_timeout = float(queue_timeout)
        # 延迟到首次使用时创建，保证在运行中的事件循环里构造
        self._sem: Optional[asyncio.Semaphore] = None
        self._waiting = 0

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    async def acquire(self) -> bool:
        if not self.enabled:
            return True
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.limit)
        sem = self._sem
        if not sem.locked():
            await sem.acquire()  # 未满时不会挂起
            return True

        self._waiting += 1
        logger.info(
            "stream gate full, request queued name=%s limit=%d waiting=%d",
            self.name, self.limit, self._waiting,
        )
        try:
            if self.queue_timeout > 0:
                await asyncio.wait_for(sem.acquire(), timeout=self.queue_timeout)
            else:
                await sem.acquire()
            return True
        except asyncio.TimeoutError:
            logger.warning(
                "stream gate queue timeout name=%s limit=%d timeout=%.1fs",
                self.name, self.limit, self.queue_timeout,
            )
            return False
        finally:
            self._waiting -= 1

    def release(self) -> None:
        if self.enabled and self._sem is not None:
            self._sem.release()


_multi_agent_gate: Optional[StreamConcurrencyGate] = None

BUSY_MESSAGE = "服务繁忙，请稍后重试"


def get_multi_agent_stream_gate() -> StreamConcurrencyGate:
    global _multi_agent_gate
    if _multi_agent_gate is None:
        _multi_agent_gate = StreamConcurrencyGate(
            "multi_agent_stream",
            settings.MULTI_AGENT_STREAM_MAX_CONCURRENCY,
            settings.MULTI_AGENT_STREAM_QUEUE_TIMEOUT,
        )
    return _multi_agent_gate


def _snapshot_annotations(annotations: List[Any]) -> List[SimpleNamespace]:
    """Copy ORM values while the async database session is still open."""
    return [SimpleNamespace(
        id=item.id,
        question=item.question,
        answer=item.answer,
        embedding=list(item.embedding) if item.embedding else None,
        created_at=item.created_at,
        updated_at=item.updated_at,
    ) for item in annotations]


class CustomJsonEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, uuid.UUID):
            return str(obj)
        if isinstance(obj, datetime):
            return obj.isoformat()
        # 原生抛出你看到的那段报错
        return super().default(obj)


def assert_not_opening_statement(db, message_id: uuid.UUID) -> None:
    """开场白（会话第一条 assistant 消息、无 parent_message_id 且无前置用户消息）
    不支持重新生成——重新生成依赖父用户消息复现上下文。

    必须在 StreamingResponse 之前调用：SSE 一旦开流（200 OK）后，generator 内抛出的
    异常无法被 FastAPI 转成干净的 HTTP 错误，前端 handleSSE 也无法弹 toast，会直接白屏。
    在此提前抛 BusinessException → 400 → 前端 handleSSE 自动 message.warning(msg)。

    软删除的 user 消息也算作"前置提问"——后续 _locate_or_restore_parent_user_message
    会把它恢复为 is_deleted=False 后继续重新生成。直接过滤掉会让"用户误删提问后想重新
    生成"被误判为开场白并报错。
    """
    from sqlalchemy import select
    from app.models import Message
    msg = db.get(Message, message_id)
    # 仅关心 assistant 消息；非 assistant 或不存在交给后续 regenerate 内的校验处理
    if not msg or msg.role != "assistant":
        return
    # 有父用户消息则不是开场白
    if msg.parent_message_id:
        return
    # 无父消息时复用 regenerate_stream 的回退逻辑：查前置用户消息；都没有即为开场白
    preceding_user = db.scalars(
        select(Message).where(
            Message.conversation_id == msg.conversation_id,
            Message.role == "user",
            Message.created_at <= msg.created_at,
        ).order_by(Message.created_at.desc()).limit(1)
    ).first()
    if not preceding_user:
        raise BusinessException("该消息是开场白，不支持重新生成", BizCode.BAD_REQUEST)


class AppChatService:
    """基于分享链接的聊天服务"""

    def __init__(self, db: Session | AsyncSession):
        self.db = db
        self.conversation_service: ConversationService = ConversationService(db)
        self.agent_service: AgentRunService = AgentRunService(db)
        self.workflow_service: WorkflowService = WorkflowService(db)

    def _uses_async_session(self) -> bool:
        return isinstance(self.db, AsyncSession)

    def _resolve_tenant_id(self, workspace_id: Optional[str]) -> Optional[uuid.UUID]:
        if not workspace_id:
            return None
        return ToolRepository.get_tenant_id_by_workspace_id(self.db, str(workspace_id))

    async def _resolve_tenant_id_async(self, workspace_id: Optional[str]) -> Optional[uuid.UUID]:
        if not workspace_id:
            return None
        if self._uses_async_session():
            return await ToolRepository.get_tenant_id_by_workspace_id_async(self.db, str(workspace_id))
        return self._resolve_tenant_id(workspace_id)

    async def _resolve_app_tenant_id_async(self, app_id: uuid.UUID) -> Optional[uuid.UUID]:
        if not self._uses_async_session():
            return self._resolve_app_tenant_id(app_id)

        async with get_async_db_context() as db:
            app = await db.get(App, app_id)
            if not app:
                return None
            return await ToolRepository.get_tenant_id_by_workspace_id_async(db, str(app.workspace_id))

    def _resolve_app_tenant_id(self, app_id: uuid.UUID) -> Optional[uuid.UUID]:
        app = self.db.get(App, app_id)
        if not app:
            return None
        return self._resolve_tenant_id(str(app.workspace_id))

    async def _db_get(self, model, identity):
        if self._uses_async_session():
            return await self.db.get(model, identity)
        return self.db.get(model, identity)

    async def _get_last_current_assistant_id(self, conversation_id) -> Optional[uuid.UUID]:
        """本轮提问之前，会话里最后一条 is_current 的 assistant 消息 ID。

        用作本轮 user 消息的 parent_message_id（user 接在用户当前所处的版本之后），
        使 _load_branch_chain 能按 parent 精确隔离各版本的后续对话，
        而不是靠时间兜底把同一批后续对话挂到每个版本上。必须在本轮消息入队之前调用。
        查询失败只降级为 None（等同旧行为），不影响对话落库。
        """
        if not conversation_id:
            return None
        try:
            conv_uuid = conversation_id if isinstance(conversation_id, uuid.UUID) else uuid.UUID(str(conversation_id))
            async with get_async_db_context() as db:
                result = await db.execute(
                    select(Message.id).where(
                        Message.conversation_id == conv_uuid,
                        Message.role == "assistant",
                        Message.is_current.is_(True),
                        Message.is_deleted.is_not(True),
                    ).order_by(Message.created_at.desc()).limit(1)
                )
                return result.scalar_one_or_none()
        except Exception as e:
            logger.warning("查询上一条当前 assistant 消息失败，user 消息不记录 parent", extra={"error": str(e)})
            return None

    async def _fetch_completed_file_metadata(self, local_ids: list[uuid.UUID]) -> dict[str, SimpleNamespace]:
        if not local_ids:
            return {}
        async with get_async_db_context() as db:
            result = await db.execute(
                select(
                    FileMetadata.id,
                    FileMetadata.file_name,
                    FileMetadata.file_size,
                ).where(
                    FileMetadata.id.in_(local_ids),
                    FileMetadata.status == "completed",
                )
            )
            # 在 Session 关闭前复制为普通值，避免调用方访问 detached ORM 实例。
            return {
                str(row.id): SimpleNamespace(
                    file_name=row.file_name,
                    file_size=row.file_size,
                )
                for row in result.all()
            }

    async def _conversation_has_messages(self, conversation_id: uuid.UUID) -> bool:
        if self._uses_async_session():
            result = await self.db.execute(
                select(Message.id)
                .where(
                    Message.conversation_id == conversation_id,
                    Message.is_deleted.is_not(True),
                )
                .order_by(Message.created_at)
                .limit(1)
            )
            return result.first() is not None
        existing_messages = self.conversation_service.message_repo.get_message_by_conversation_id(
            conversation_id=conversation_id,
            limit=1,
        )
        return len(existing_messages) > 0

    async def _resolve_cluster_opening(
            self,
            orchestrator: Any,
            conversation_id: uuid.UUID,
            variables: Optional[Dict[str, Any]],
    ) -> tuple:
        """集群新会话开场白：仅 features.opening_statement 开启时才查库判断新会话。

        向后兼容：存量集群没有 features → 直接返回 (None, [])，不产生任何额外查询。
        失败降级为无开场白，不阻断对话。
        """
        features = getattr(orchestrator, "_features", None) or {}
        opening_cfg = features.get("opening_statement")
        if not (isinstance(opening_cfg, dict) and opening_cfg.get("enabled") and opening_cfg.get("statement")):
            return None, []
        try:
            is_new_conversation = not await self._conversation_has_messages(conversation_id)
            from app.services.cluster_chat_features import resolve_opening

            return resolve_opening(features, variables, is_new_conversation)
        except Exception as e:  # noqa: BLE001 - 开场白是增量能力
            logger.warning(f"集群开场白解析失败（已跳过）: {e}")
            return None, []

    async def _cluster_annotation_hit(
            self,
            config: Any,
            message: str,
            conversation_id: uuid.UUID,
            message_id: uuid.UUID,
            user_message_id: uuid.UUID,
            storage_type: Optional[str] = None,
            user_rag_memory_id: Optional[str] = None,
            source: str = "",
    ) -> Optional[dict]:
        """集群标注命中（对齐 Agent 应用）：命中则落库 user/assistant 消息并返回标注结果。

        向后兼容：按 app_id 查 AppAnnotationSetting，未配置/未启用/无标注一律返回 None，
        调用方继续走正常编排；任何异常也降级为 None（标注是增量能力，不阻断对话）。
        记忆派发只在集群记忆开关（supervisor_config.memory.enabled）开启时进行。
        """
        try:
            from app.models.annotation_model import HitLogSource

            match = await self._check_annotation_match_async(
                config.app_id, message, source=source or HitLogSource.EXTERNAL
            )
            if not match:
                return None
            answer = match["answer"]
            # user 消息接在用户当前所处的 assistant 版本之后（须在本轮消息写入前查询）
            _user_parent_id = await self._get_last_current_assistant_id(conversation_id)
            await self.conversation_service.add_message_async(
                message_id=user_message_id,
                conversation_id=conversation_id,
                role="user",
                content=message,
                meta_data={"files": []},
                parent_message_id=_user_parent_id,
            )
            await self.conversation_service.add_message_async(
                message_id=message_id,
                conversation_id=conversation_id,
                role="assistant",
                content=answer,
                meta_data={"usage": {}},
            )
            supervisor_config = getattr(config, "supervisor_config", None)
            if hasattr(supervisor_config, "model_dump"):
                supervisor_config = supervisor_config.model_dump()
            memory_cfg = (supervisor_config or {}).get("memory") if isinstance(supervisor_config, dict) else None
            if isinstance(memory_cfg, dict) and memory_cfg.get("enabled"):
                await self.conversation_service.dispatch_memory_pair(
                    conversation_id,
                    user_message={"id": user_message_id, "content": message, "meta_data": {"files": []}},
                    assistant_message={"id": message_id, "content": answer, "meta_data": {"usage": {}}},
                    storage_type=storage_type or "neo4j",
                    user_rag_memory_id=user_rag_memory_id or "",
                )
            return match
        except Exception as e:  # noqa: BLE001 - 标注是增量能力
            logger.warning(f"集群标注命中处理失败（已跳过，走正常编排）: {e}")
            return None

    async def _build_cluster_files_persist(
            self,
            files: list[FileInput],
            orchestrator: Any,
    ) -> tuple:
        """集群本轮附件的落库内容（与 Agent 应用同口径）。

        试运行入口（MultiAgentService.run/run_stream）委托本方法，与分享端共用一份实现，
        避免"首轮能解析附件、重新生成取不到"这类落库口径漂移。

        Returns:
            (files_meta, history_files)：files_meta 写 user 消息 meta.files；
            history_files 仅在主管实际处理过附件时非空（供后续轮次水合历史）。
        """
        files_meta: list = []
        local_ids = [
            f.upload_file_id for f in files
            if f.transfer_method.value == "local_file" and f.upload_file_id
            and (not f.name or not f.size)
        ]
        meta_map = await self._fetch_completed_file_metadata(local_ids) if local_ids else {}
        for f in files:
            name, size = f.name, f.size
            if f.transfer_method.value == "local_file" and f.upload_file_id and (not name or not size):
                meta = meta_map.get(str(f.upload_file_id))
                if meta:
                    name = name or meta.file_name
                    size = size or meta.file_size
            files_meta.append(serialize_file_reference(f, name=name, size=size))

        history_files = None
        processed_files = getattr(orchestrator, "_turn_processed_files", None)
        if processed_files:
            history_files = {
                "content": sanitize_processed_files_for_history(processed_files),
                "provider": getattr(orchestrator, "_turn_files_provider", None),
            }
        return files_meta, history_files

    async def _record_api_key_usage(self, api_key_id: uuid.UUID | None) -> bool:
        if not api_key_id:
            return False
        if self._uses_async_session():
            async with get_async_db_context() as db:
                return await ModelApiKeyService.record_api_key_usage_bridge_async(db, api_key_id)
        return await ModelApiKeyService.record_api_key_usage_bridge_async(self.db, api_key_id)

    async def _release_db_connection(self) -> None:
        try:
            if self._uses_async_session():
                await self.db.close()
            else:
                self.db.close()
        except Exception as e:
            logger.warning(f"Failed to release DB connection: {e}")

    @staticmethod
    def _append_history_message(
            history: Optional[List[dict]],
            *,
            role: str,
            content: Any,
    ) -> List[dict]:
        next_history = list(history or [])
        next_history.append({"role": role, "content": content})
        return next_history

    async def _create_agent_execution(self, repo: AgentExecutionRepository, execution: AgentExecution) -> uuid.UUID:
        if self._uses_async_session():
            async with get_async_db_context() as db:
                db.add(execution)
                await db.commit()
                await db.refresh(execution)
                return execution.id
        created = repo.create(execution)
        self.db.commit()
        return created.id

    async def _update_agent_execution(
            self,
            repo: AgentExecutionRepository,
            execution_id: uuid.UUID,
            **kwargs,
    ) -> None:
        if self._uses_async_session():
            async with get_async_db_context() as db:
                await AgentExecutionRepository(db).update_completed_async(execution_id, **kwargs)
            return
        repo.update_completed(execution_id, **kwargs)



    async def _check_annotation_match_async(
            self,
            app_id: uuid.UUID,
            message: str,
            source: str = "",
    ) -> Optional[dict]:
        if not self._uses_async_session():
            return self._check_annotation_match(app_id, message, source)

        try:
            from app.models.annotation_model import AppAnnotation, AppAnnotationHitLog, AppAnnotationSetting

            async with get_async_db_context() as db:
                result = await db.execute(
                    select(AppAnnotationSetting).where(AppAnnotationSetting.app_id == app_id).limit(1)
                )
                setting = result.scalar_one_or_none()
                if not setting or not setting.enabled or not setting.model_config_id:
                    return None

                result = await db.execute(
                    select(AppAnnotation).where(
                        AppAnnotation.app_id == app_id,
                        AppAnnotation.is_active == 1,
                    )
                )
                annotations = _snapshot_annotations(list(result.scalars().all()))
                if not annotations:
                    return None

                tenant_id = await self._resolve_app_tenant_id_async(app_id)
                embedding_ref = await ModelApiKeyService.resolve_invoke_ref_async(
                    db,
                    setting.model_config_id,
                    tenant_id=tenant_id,
                )
                if not embedding_ref:
                    return None
                threshold = setting.similarity_threshold

            query_embedding = await asyncio.to_thread(
                AnnotationService.generate_embedding, message, embedding_ref
            )
            best_match = None
            best_similarity = 0.0
            for annotation in annotations:
                if not annotation.embedding:
                    continue
                similarity = AnnotationService.cosine_similarity(query_embedding, annotation.embedding)
                if similarity > best_similarity:
                    best_similarity = similarity
                    best_match = annotation

            if not best_match or best_similarity < threshold:
                return None

            async with get_async_db_context() as db:
                annotation = await db.get(AppAnnotation, best_match.id)
                if not annotation:
                    return None
                annotation.hit_count = int(annotation.hit_count or 0) + 1
                db.add(
                    AppAnnotationHitLog(
                        annotation_id=annotation.id,
                        app_id=app_id or annotation.app_id,
                        source=source,
                        query=message,
                        matched_question=annotation.question,
                        answer=annotation.answer,
                        similarity=best_similarity,
                    )
                )
                await db.commit()

            return {
                "annotation_id": str(best_match.id),
                "question": best_match.question,
                "answer": best_match.answer,
                "similarity": best_similarity,
            }
        except Exception as e:
            logger.error(f"标注匹配失败: {e}")
            return None

    def _check_annotation_match(self, app_id: uuid.UUID, message: str, source: str = "") -> Optional[dict]:
        """检查是否命中标注

        Args:
            app_id: 应用ID
            message: 用户消息
            source: 来源（用于记录命中来源）

        Returns:
            命中返回标注结果字典，未命中返回None
        """
        try:
            from app.services.annotation_service import AnnotationService
            service = AnnotationService(self.db)
            setting = service.get_setting(app_id)
            if not setting or not setting.enabled:
                return None
            if not setting.model_config_id:
                return None

            annotations = service.repo.get_all_active_by_app(app_id)
            if not annotations:
                return None

            tenant_id = self._resolve_app_tenant_id(app_id)
            embedding_ref = ModelApiKeyService.resolve_invoke_ref(
                self.db,
                setting.model_config_id,
                tenant_id=tenant_id,
            )
            if not embedding_ref:
                return None

            result = service.find_best_match(
                query=message,
                annotations=annotations,
                threshold=setting.similarity_threshold,
                embedding_ref=embedding_ref,
                app_id=app_id,
                source=source,
            )
            return result
        except Exception as e:
            logger.error(f"标注匹配失败: {e}")
            return None

    async def _load_annotation_context_evidence(self, app_id: uuid.UUID, message: str) -> List[ContextEvidence]:
        """延迟查询候选标注；只由成功产生证据的知识库/记忆工具触发。"""
        try:
            from app.models.annotation_model import AppAnnotation, AppAnnotationSetting
            embedding_ref = None
            if self._uses_async_session():
                async with get_async_db_context() as db:
                    setting = (await db.execute(select(AppAnnotationSetting).where(
                        AppAnnotationSetting.app_id == app_id).limit(1))).scalar_one_or_none()
                    if not setting or not setting.enabled or not setting.model_config_id:
                        return []
                    annotations = _snapshot_annotations(list((await db.execute(select(AppAnnotation).where(
                        AppAnnotation.app_id == app_id, AppAnnotation.is_active == 1))).scalars().all()))
                    tenant_id = await self._resolve_app_tenant_id_async(app_id)
                    embedding_ref = await ModelApiKeyService.resolve_invoke_ref_async(
                        db, setting.model_config_id, tenant_id=tenant_id)
            else:
                service = AnnotationService(self.db)
                setting = service.get_setting(app_id)
                if not setting or not setting.enabled or not setting.model_config_id:
                    return []
                annotations = service.repo.get_all_active_by_app(app_id)
                embedding_ref = ModelApiKeyService.resolve_invoke_ref(
                    self.db, setting.model_config_id, tenant_id=self._resolve_app_tenant_id(app_id))
            if not annotations or not embedding_ref:
                return []
            candidates = await asyncio.to_thread(
                AnnotationService.find_context_candidates,
                message, annotations, embedding_ref, 0.6, 3,
            )
            logger.info(
                "[上下文组装] 标注候选 | "
                f"应用={str(app_id)[:8]} | 标注总数={len(annotations)} | "
                f"候选={len(candidates)} | 阈值=0.6 | top_k=3",
                extra={
                    "app_id": str(app_id),
                    "annotation_total": len(annotations),
                    "candidate_count": len(candidates),
                    "threshold": 0.6,
                    "top_k": 3,
                },
            )
            return [ContextEvidence(
                source_type="annotation", source_id=item["annotation_id"],
                content=f"参考问题：{item['question']}\n参考答案：{item['answer']}",
                score=item["similarity"], created_at=item.get("created_at"),
                updated_at=item.get("updated_at"), metadata={"question": item["question"]},
            ) for item in candidates]
        except Exception:
            logger.warning("标注上下文候选加载失败", exc_info=True)
            return []

    @bind_usage("app", "config.app_id")
    async def agent_chat(
            self,
            message: str,
            conversation_id: uuid.UUID,
            config: AgentConfig,
            files: list[FileInput],
            user_id: str,
            variables: Optional[Dict[str, Any]] = None,
            web_search: bool = False,
            memory: bool = True,
            storage_type: Optional[str] = None,
            user_rag_memory_id: Optional[str] = None,
            workspace_id: Optional[str] = None,
            use_source_knowledge_workspace: bool = False,
            source: str = "",
            history: Optional[List[Dict[str, Any]]] = None,
            skip_save: bool = False,
            parent_message_id: Optional[uuid.UUID] = None,
            version: int = 1,
    ) -> Dict[str, Any]:
        """聊天（非流式）"""
        start_time = time.time()
        message_id = uuid.uuid4()
        user_message_id = uuid.uuid4()

        # 检查标注命中
        from app.models.annotation_model import HitLogSource
        annotation_match = await self._check_annotation_match_async(
            config.app_id,
            message,
            source=source or HitLogSource.EXTERNAL
        )
        if annotation_match:
            message_id = uuid.uuid4()
            user_message_id = uuid.uuid4()
            await self.conversation_service.add_message_async(
                message_id=user_message_id,
                conversation_id=conversation_id,
                role="user",
                content=message,
                meta_data={"files": []}
            )
            await self.conversation_service.add_message_async(
                message_id=message_id,
                conversation_id=conversation_id,
                role="assistant",
                content=annotation_match["answer"],
                meta_data={"usage": {}}
            )
            # messages-memory-decoupling Phase 2: 记忆批量派发收敛到公共 helper。
            await self.conversation_service.dispatch_memory_pair(
                conversation_id,
                user_message={"id": user_message_id, "content": message, "meta_data": {"files": []}},
                assistant_message={"id": message_id, "content": annotation_match["answer"], "meta_data": {"usage": {}}},
                storage_type=storage_type or "neo4j",
                user_rag_memory_id=user_rag_memory_id or "",
            )
            elapsed_time = time.time() - start_time
            return {
                "conversation_id": str(conversation_id),
                "message_id": str(message_id),
                "user_message_id": str(user_message_id),
                "message": annotation_match["answer"],
                "reasoning_content": None,
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                "elapsed_time": elapsed_time,
                "suggested_questions": [],
                "citations": [],
                "audio_url": None,
                "audio_status": None
            }

        # 应用 features 配置
        features_config: dict = config.features or {}
        if hasattr(features_config, 'model_dump'):
            features_config = features_config.model_dump()
        web_search_feature = features_config.get("web_search", {})
        if not (isinstance(web_search_feature, dict) and web_search_feature.get("enabled")):
            web_search = False

        # 校验文件上传
        self.agent_service._validate_file_upload(features_config, files)

        # 情绪感知回复（App 开关；关闭时返回 None，全程不做任何情绪处理）。
        # 提前启动，与下面的工具/提示词/上下文引擎/多模态准备并发执行，避免串行增加首字延迟；
        # 结果在创建 ToolOrchestrator / LangChainAgent 之前统一 await 并注入。
        emotion_detection = start_emotion_detection(features_config, message)

        variables = self.agent_service.prepare_variables(variables, config.variables)

        # 获取模型配置ID
        model_config_id = config.default_model_config_id
        tenant_id = await self._resolve_tenant_id_async(workspace_id)
        api_key_obj = await ModelApiKeyService.resolve_runtime_api_key_bridge_or_raise_async(
            self.db,
            model_config_id,
            tenant_id=tenant_id,
        )
        if not api_key_obj:
            await ModelConfigService.raise_model_unavailable_bridge_async(
                self.db, model_config_id, tenant_id=tenant_id
            )
        # 远端模式（G3）：非解密视图供 invoke 接缝与多模态格式化使用；
        # 明文凭据仅留在本进程供模型调用、TTS 与用量归因。
        model_view = await ModelConfigService.get_runtime_model_view_bridge_async(
            self.db,
            model_config_id,
            tenant_id=tenant_id,
        )
        # 处理系统提示词（支持变量替换）
        system_prompt = config.system_prompt
        if variables:
            system_prompt_rendered = render_prompt_message(
                system_prompt,
                PromptMessageRole.USER,
                variables
            )
            system_prompt = system_prompt_rendered.get_text_content() or system_prompt

        # 并行加载工具/技能/知识库/记忆配置（各自独立 DB 会话，无相互依赖）
        tools = []
        _ws_id = uuid.UUID(workspace_id) if isinstance(workspace_id, str) else workspace_id
        knowledge_workspace_id = None if use_source_knowledge_workspace else _ws_id
        coros = [
            self.agent_service.load_tools_config(config.tools, web_search, tenant_id, user_id, workspace_id),
            self.agent_service.load_skill_config(config.skills, message, tenant_id, user_id, workspace_id),
            self.agent_service.load_knowledge_retrieval_config(
                config.knowledge_retrieval,
                user_id,
                app_id=config.app_id,
                workspace_id=knowledge_workspace_id,
                source=KnowledgeRetrievalSource.AGENT,
            ),
        ]
        if memory:
            coros.append(
                self.agent_service.load_memory_config(
                    config.memory, user_id, _ws_id, storage_type, user_rag_memory_id,
                    app_id=config.app_id,
                )
            )
        parallel_results = await asyncio.gather(*coros, return_exceptions=True)

        base_tools = parallel_results[0]
        skill_result = parallel_results[1]
        kb_result = parallel_results[2]
        memory_result = parallel_results[3] if memory else None

        if not isinstance(base_tools, Exception):
            tools.extend(base_tools)
        else:
            logger.warning("load_tools_config failed: %s", base_tools)

        if not isinstance(skill_result, Exception) and skill_result is not None:
            skill_tools, skill_prompts = skill_result
            tools.extend(skill_tools)
            if skill_prompts:
                system_prompt = f"{system_prompt}\n\n{skill_prompts}"
        elif isinstance(skill_result, Exception):
            logger.warning("load_skill_config failed: %s", skill_result)

        if not isinstance(kb_result, Exception) and kb_result is not None:
            kb_tools, citations_collector = kb_result
            tools.extend(kb_tools)
        elif isinstance(kb_result, Exception):
            logger.warning("load_knowledge_retrieval_config failed: %s", kb_result)
            citations_collector = []

        if memory_result is not None and not isinstance(memory_result, Exception):
            memory_tools, _ = memory_result
            tools.extend(memory_tools)
        elif isinstance(memory_result, Exception):
            logger.warning("load_memory_config failed: %s", memory_result)

        # 获取模型参数
        model_parameters = config.model_parameters
        async def load_annotation_context():
            return await self._load_annotation_context_evidence(config.app_id, message)

        system_prompt = append_external_context_rule(system_prompt)

        # 加载历史消息（包含开场白）
        used_context_engine = False
        if history is None:
            context_engine_manager = ContextEngineManager(self.db)
            prepared_input = await context_engine_manager.prepare_app_agent_input(
                features=features_config,
                conversation_id=conversation_id,
                system_prompt=system_prompt,
                current_input=message,
                current_provider=api_key_obj.provider,
                legacy_max_history=settings.AGENT_MAX_HISTORY,
                model_config_id=config.default_model_config_id,
            )
            if prepared_input:
                system_prompt, history = prepared_input
                used_context_engine = True
            else:
                history = await self.conversation_service.get_conversation_history(
                    conversation_id=conversation_id,
                    max_history=settings.AGENT_MAX_HISTORY,
                    current_provider=api_key_obj.provider,
                )

        # 如果是新会话且有开场白，作为第一条 assistant 消息写入数据库
        is_new_conversation = not await self._conversation_has_messages(conversation_id)
        if is_new_conversation:
            opening, suggested_questions = self.agent_service._get_opening_statement(features_config, True, variables)
            if opening:
                await self.conversation_service.add_message_async(
                    conversation_id=conversation_id,
                    role="assistant",
                    content=opening,
                    meta_data={"suggested_questions": suggested_questions}
                )
                # 重新加载历史（包含刚写入的开场白）
                history = await self.conversation_service.get_conversation_history(
                    conversation_id=conversation_id,
                    max_history=settings.AGENT_MAX_HISTORY,
                    current_provider=api_key_obj.provider,
                )

        # 处理多模态文件
        processed_files = None
        # 仅用于发给 LLM 的用户消息（追加本轮图片清单），不污染入库原文 message
        llm_message = message
        if files:
            multimodal_service = MultimodalService(self.db, model_view)
            fu_config = features_config.get("file_upload", {})
            if hasattr(fu_config, "model_dump"):
                fu_config = fu_config.model_dump()
            doc_img_recognition = isinstance(fu_config, dict) and fu_config.get("document_image_recognition", False)
            processed_files = await multimodal_service.process_files(
                files,
                document_image_recognition=doc_img_recognition,
                workspace_id=workspace_id,
                file_upload_config=fu_config if isinstance(fu_config, dict) else None,
            )
            logger.info(f"处理了 {len(processed_files)} 个文件")
            for tool in tools:
                set_uploaded_files = getattr(tool, "set_uploaded_files", None)
                if callable(set_uploaded_files):
                    set_uploaded_files(files)
            # 在发给 LLM 的用户消息中列出本轮图片及编号，供模型按需显式触发图片检索
            image_manifest, _ = build_uploaded_images_manifest(files)
            if image_manifest:
                llm_message = f"{message}\n\n{image_manifest}"
            if doc_img_recognition and Modality.IMAGE in (api_key_obj.input_modalities or []) and any(
                f.type == FileType.DOCUMENT for f in files
            ):
                system_prompt += (
                    "\n\n文档文字中可能包含图片位置标记如 [图片 第2页 第1张]。"
                    "对应图片已作为独立视觉输入提供，请结合位置标记和视觉内容理解文档；"
                    "不要在回答中输出任何文件地址、存储路径或内部标识。"
                )

        # 情绪感知回复：等待识别结果 → 成功则写缓存并注入「固定原则+本轮策略」；失败/未命中则提示词原样不动。
        # 必须在 ToolOrchestrator / LangChainAgent 之前完成，保证它们拿到的是最终提示词。
        # write_cache=memory：记忆关闭时 dispatcher 不派发快写，缓存无消费方，不写避免孤儿 key。
        system_prompt = await apply_emotion_detection(
            system_prompt, emotion_detection, user_message_id,
            app_id=config.app_id, tenant_id=tenant_id, write_cache=memory,
        )

        # 弱模型：用 ReAct prompt 驱动多轮工具调用，将轨迹注入 system_prompt
        features = [str(item) for item in (api_key_obj.features or [])]
        orchestrator_node_executions = []
        use_agent_mode = ModelFeature.FUNCTION_CALL in features
        if self._uses_async_session():
            await end_read_transaction(self.db, "agent_chat.before_tool_orchestrator")
        if not use_agent_mode and tools:
            system_prompt, orchestrator_node_executions = await ToolOrchestrator.create_and_run(
                tools=tools,
                system_prompt=system_prompt,
                message=message,
                history=history,
                model_view=model_view,
                effective_params=model_parameters,
                processed_files=processed_files,
                context_evidence_loader=load_annotation_context,
            )
            tools = []

        # 创建 LangChain Agent（远端模式：身份/能力事实取非解密视图，凭据不上送）
        agent = LangChainAgent(
            model_name=api_key_obj.model_name,
            model_view=model_view,
            provider=api_key_obj.provider,
            temperature=model_parameters.get("temperature", 0.7),
            max_tokens=model_parameters.get("max_tokens", 2000),
            system_prompt=system_prompt,
            tools=tools,
            deep_thinking=model_parameters.get("deep_thinking", False),
            thinking_budget_tokens=model_parameters.get("thinking_budget_tokens"),
            json_output=model_parameters.get("json_output", False),
            context_query=message,
            context_base_text=system_prompt + "\n" + str(history) + "\n" + message,
            context_evidence_loader=load_annotation_context,
        )

        # 为需要运行时上下文的工具注入上下文
        for t in tools:
            if hasattr(t, 'tool_instance') and hasattr(t.tool_instance, 'set_runtime_context'):
                t.tool_instance.set_runtime_context(
                    user_id=user_id or "anonymous",
                    conversation_id=str(conversation_id) if conversation_id else None,
                    uploaded_files=processed_files or []
                )

        # 创建 Agent 执行记录（pending 状态，对齐工作流行为）
        from app.models.app_model import App
        agent_exec_repo = AgentExecutionRepository(self.db)
        app_obj = await self._db_get(App, config.app_id)
        agent_execution = AgentExecution(
            app_id=config.app_id,
            conversation_id=conversation_id,
            message_id=None,
            agent_config_id=config.id,
            release_id=app_obj.current_release_id if app_obj else None,
            triggered_by=None,
            steps=[],
            status="running",
            started_at=parse_timestamp_to_utc_naive(start_time),
            meta_data={
                "model": api_key_obj.model_name,
                "provider": api_key_obj.provider,
            },
        )
        agent_execution_id = await self._create_agent_execution(agent_exec_repo, agent_execution)
        # Return the read connection to the pool before waiting on the model.
        if self._uses_async_session():
            await end_read_transaction(self.db, "agent_chat.before_llm")

        try:
            # 调用 Agent（支持多模态）
            result = await agent.chat(
                message=llm_message,
                history=history,
                context=None,
                files=processed_files
            )
        except Exception as e:
            # Agent 执行失败，更新记录为 failed
            elapsed_time = time.time() - start_time
            display_error, error_detail = self._build_failure_display(e)
            await self._update_agent_execution(
                agent_exec_repo,
                execution_id=agent_execution_id,
                steps=[],
                status="failed",
                elapsed_time=elapsed_time,
                error_message=str(e)[:2000],
            )
            if not skip_save:
                try:
                    from app.services.batch_persist_queue import BatchPersistQueue, PersistTask
                    await BatchPersistQueue.enqueue(PersistTask(
                        task_type="save_failed_message",
                        args={
                            "conversation_id": str(conversation_id),
                            "user_message_id": str(user_message_id),
                            "message_id": str(message_id),
                            "user_message_content": message,
                            "files_meta": [],
                            "error_message": display_error,
                            "error_detail": error_detail,
                        },
                    ))
                except Exception:
                    pass
            raise

        await self._record_api_key_usage(api_key_obj.id)

        elapsed_time = time.time() - start_time

        # suggested_questions
        suggested_questions = []
        sq_config = features_config.get("suggested_questions_after_answer", {})
        if isinstance(sq_config, dict) and sq_config.get("enabled"):
            suggested_questions = await self.agent_service._generate_suggested_questions(
                features_config, result["content"],
                model_view, {}
            )

        audio_url = await self.agent_service._generate_tts(
            features_config, result["content"],
            {"model_name": api_key_obj.model_name, "api_key": api_key_obj.api_key,
             "api_base": api_key_obj.api_base, "provider": api_key_obj.provider},
            tenant_id=tenant_id, workspace_id=workspace_id
        )

        # 过滤 citations（只调用一次）
        filtered_citations = self.agent_service._filter_citations(features_config, citations_collector)

        # 构建用户消息内容（含多模态文件）
        human_meta = {
            "files": [],
            "history_files": {}
        }
        assistant_meta = {
            "model": api_key_obj.model_name,
            "usage": result.get("usage", {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}),
            "audio_url": None,
            "citations": filtered_citations,
            "suggested_questions": suggested_questions,
            "reasoning_content": result.get("reasoning_content")
        }
        if files:
            local_ids = [f.upload_file_id for f in files
                         if f.transfer_method.value == "local_file" and f.upload_file_id
                         and (not f.name or not f.size)]
            meta_map = {}
            if local_ids:
                meta_map = await self._fetch_completed_file_metadata(local_ids)
            for f in files:
                name, size = f.name, f.size
                if f.transfer_method.value == "local_file" and f.upload_file_id and (not name or not size):
                    meta = meta_map.get(str(f.upload_file_id))
                    if meta:
                        name = name or meta.file_name
                        size = size or meta.file_size
                human_meta["files"].append(serialize_file_reference(f, name=name, size=size))

        if processed_files:
            human_meta["history_files"] = {
                "content": sanitize_processed_files_for_history(processed_files),
                "provider": api_key_obj.provider,
            }

        if audio_url:
            assistant_meta["audio_url"] = audio_url
        # 长期记忆写入由 conversation_service.add_message → MemoryWriteDispatcher 统一接管，
        # 这里不再触发老的 write_long_term 路径。
        if not skip_save:
            await self.conversation_service.add_message_async(
                message_id=user_message_id,
                conversation_id=conversation_id,
                role="user",
                content=message,
                meta_data=human_meta,
            )
            await self.conversation_service.add_message_async(
                message_id=message_id,
                conversation_id=conversation_id,
                role="assistant",
                content=result["content"],
                meta_data=assistant_meta,
            )
            # messages-memory-decoupling Phase 2: 记忆批量派发收敛到公共 helper。
            await self.conversation_service.dispatch_memory_pair(
                conversation_id,
                user_message={"id": user_message_id, "content": message, "meta_data": human_meta, "should_memorize": memory},
                assistant_message={"id": message_id, "content": result["content"], "meta_data": assistant_meta, "should_memorize": memory},
                storage_type=storage_type or "neo4j",
                user_rag_memory_id=user_rag_memory_id or "",
            )
            if used_context_engine:
                _ctx_kwargs = dict(
                    features=features_config,
                    conversation_id=conversation_id,
                    current_provider=api_key_obj.provider,
                    legacy_max_history=settings.AGENT_MAX_HISTORY,
                    model_config_id=config.default_model_config_id,
                )
                async def _run_after_turn(kwargs=_ctx_kwargs):
                    async with get_async_db_context() as db2:
                        await ContextEngineManager(db2).after_app_turn(**kwargs)
                asyncio.create_task(_run_after_turn())
        else:
            new_msg = Message(
                id=message_id,
                conversation_id=conversation_id,
                role="assistant",
                content=result["content"],
                version=version,
                is_current=True,
                parent_message_id=parent_message_id,
                meta_data=assistant_meta,
            )
            self.db.add(new_msg)
            conv = await self._db_get(Conversation, conversation_id)
            if conv:
                conv.message_count += 1

            if self._uses_async_session():
                await self.db.commit()
            else:
                self.db.commit()
        # 更新 Agent 执行记录为 completed
        node_executions = orchestrator_node_executions + result.get("node_executions", [])
        await self._update_agent_execution(
            agent_exec_repo,
            execution_id=agent_execution_id,
            steps=node_executions,
            status="completed",
            elapsed_time=elapsed_time,
            token_usage=result.get("usage"),
            message_id=message_id,
        )

        return {
            "conversation_id": conversation_id,
            "message_id": str(message_id),
            "user_message_id": str(user_message_id),
            "message": result["content"],
            "reasoning_content": result.get("reasoning_content"),
            "usage": result.get("usage", {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0
            }),
            "elapsed_time": elapsed_time,
            "suggested_questions": suggested_questions,
            "citations": filtered_citations,
            "audio_url": audio_url,
            "audio_status": "pending" if audio_url else None
        }

    @bind_usage("app", "config.app_id")
    async def agent_chat_stream(
            self,
            message: str,
            conversation_id: uuid.UUID,
            config: AgentConfig,
            files: list[FileInput],
            user_id: Optional[str] = None,
            variables: Optional[Dict[str, Any]] = None,
            web_search: bool = False,
            memory: bool = True,
            storage_type: Optional[str] = None,
            user_rag_memory_id: Optional[str] = None,
            workspace_id: Optional[str] = None,
            use_source_knowledge_workspace: bool = False,
            source: str = "",
            history: Optional[List[Dict[str, Any]]] = None,
            skip_save: bool = False,
            parent_message_id: Optional[uuid.UUID] = None,
            version: int = 1,
    ) -> AsyncGenerator[str, None]:
        """聊天（流式）"""

        save_messages_enqueued = False

        try:
            memory_trace = MessageTrace()
            tool_steps = ToolStepCollector()
            start_time = time.time()
            message_id = uuid.uuid4()
            user_message_id = uuid.uuid4()

            # 检查标注命中
            from app.models.annotation_model import HitLogSource
            annotation_match = await self._check_annotation_match_async(
                config.app_id,
                message,
                source=source or HitLogSource.EXTERNAL
            )
            if annotation_match:
                await self.conversation_service.add_message_async(
                    message_id=user_message_id,
                    conversation_id=conversation_id,
                    role="user",
                    content=message,
                    meta_data={"files": []}
                )
                await self.conversation_service.add_message_async(
                    message_id=message_id,
                    conversation_id=conversation_id,
                    role="assistant",
                    content=annotation_match["answer"],
                    meta_data={"usage": {}}
                )
                # messages-memory-decoupling Phase 2: 记忆批量派发收敛到公共 helper。
                await self.conversation_service.dispatch_memory_pair(
                    conversation_id,
                    user_message={"id": user_message_id, "content": message, "meta_data": {"files": []}},
                    assistant_message={"id": message_id, "content": annotation_match["answer"], "meta_data": {"usage": {}}},
                    storage_type=storage_type or "neo4j",
                    user_rag_memory_id=user_rag_memory_id or "",
                )
                yield f"event: start\ndata: {json.dumps({'conversation_id': str(conversation_id), 'message_id': str(message_id), 'user_message_id': str(user_message_id)}, ensure_ascii=False)}\n\n"
                yield f"event: message\ndata: {json.dumps({'content': annotation_match['answer'], 'conversation_id': str(conversation_id)}, ensure_ascii=False)}\n\n"
                yield f"event: end\ndata: {json.dumps({'elapsed_time': time.time() - start_time, 'message_length': len(annotation_match['answer']), 'usage': {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}, 'last_seq': tool_steps.last_seq(), 'last_message': {'seq': None, 'content': annotation_match['answer']}}, ensure_ascii=False)}\n\n"
                return

            # 应用 features 配置
            features_config: dict = config.features or {}
            if hasattr(features_config, 'model_dump'):
                features_config = features_config.model_dump()
            web_search_feature = features_config.get("web_search", {})
            if not (isinstance(web_search_feature, dict) and web_search_feature.get("enabled")):
                web_search = False

            # 校验文件上传
            self.agent_service._validate_file_upload(features_config, files)

            # 情绪感知回复（App 开关；关闭时返回 None，全程不做任何情绪处理）。
            # 提前启动，与提示词/上下文引擎/多模态准备并发，避免串行增加首字延迟。
            emotion_detection = start_emotion_detection(features_config, message)

            yield f"event: start\ndata: {json.dumps({'conversation_id': str(conversation_id), 'message_id': str(message_id), 'user_message_id': str(user_message_id)}, ensure_ascii=False)}\n\n"

            variables = self.agent_service.prepare_variables(variables, config.variables)
            # 获取模型配置ID
            model_config_id = config.default_model_config_id
            tenant_id = await self._resolve_tenant_id_async(workspace_id)
            api_key_obj = await ModelApiKeyService.resolve_runtime_api_key_bridge_or_raise_async(
                self.db,
                model_config_id,
                tenant_id=tenant_id,
            )
            if not api_key_obj:
                await ModelConfigService.raise_model_unavailable_bridge_async(
                    self.db, model_config_id, tenant_id=tenant_id
                )
            # 远端模式（G3）：非解密视图供 invoke 接缝与多模态格式化使用；
            # 明文凭据仅留在本进程供模型调用、TTS 与用量归因。
            model_view = await ModelConfigService.get_runtime_model_view_bridge_async(
                self.db,
                model_config_id,
                tenant_id=tenant_id,
            )
            # 处理系统提示词（支持变量替换）
            system_prompt = config.system_prompt
            if variables:
                system_prompt_rendered = render_prompt_message(
                    system_prompt,
                    PromptMessageRole.USER,
                    variables
                )
                system_prompt = system_prompt_rendered.get_text_content() or system_prompt

            # 并行加载工具/技能/知识库/记忆配置（各自独立 DB 会话，无相互依赖）
            tools = []
            _ws_id = uuid.UUID(workspace_id) if isinstance(workspace_id, str) else workspace_id
            knowledge_workspace_id = None if use_source_knowledge_workspace else _ws_id
            coros = [
                self.agent_service.load_tools_config(config.tools, web_search, tenant_id, user_id, workspace_id),
                self.agent_service.load_skill_config(config.skills, message, tenant_id, user_id, workspace_id),
                self.agent_service.load_knowledge_retrieval_config(
                    config.knowledge_retrieval,
                    user_id,
                    app_id=config.app_id,
                    workspace_id=knowledge_workspace_id,
                    source=KnowledgeRetrievalSource.AGENT,
                ),
            ]
            if memory:
                coros.append(
                    self.agent_service.load_memory_config(
                        config.memory, user_id, _ws_id, storage_type, user_rag_memory_id,
                        app_id=config.app_id,
                    )
                )
            parallel_results = await asyncio.gather(*coros, return_exceptions=True)

            base_tools = parallel_results[0]
            skill_result = parallel_results[1]
            kb_result = parallel_results[2]
            memory_result = parallel_results[3] if memory else None

            if not isinstance(base_tools, Exception):
                tools.extend(base_tools)
            else:
                logger.warning("load_tools_config failed: %s", base_tools)

            if not isinstance(skill_result, Exception) and skill_result is not None:
                skill_tools, skill_prompts = skill_result
                tools.extend(skill_tools)
                if skill_prompts:
                    system_prompt = f"{system_prompt}\n\n{skill_prompts}"
            elif isinstance(skill_result, Exception):
                logger.warning("load_skill_config failed: %s", skill_result)

            if not isinstance(kb_result, Exception) and kb_result is not None:
                kb_tools, citations_collector = kb_result
                tools.extend(kb_tools)
            elif isinstance(kb_result, Exception):
                logger.warning("load_knowledge_retrieval_config failed: %s", kb_result)
                citations_collector = []

            if memory_result is not None and not isinstance(memory_result, Exception):
                memory_tools, _ = memory_result
                tools.extend(memory_tools)
            elif isinstance(memory_result, Exception):
                logger.warning("load_memory_config failed: %s", memory_result)

            # 获取模型参数
            model_parameters = config.model_parameters
            async def load_annotation_context():
                return await self._load_annotation_context_evidence(config.app_id, message)

            system_prompt = append_external_context_rule(system_prompt)

            # 加载历史消息（包含开场白）
            used_context_engine = False
            if history is None:
                context_engine_manager = ContextEngineManager(self.db)
                prepared_input = await context_engine_manager.prepare_app_agent_input(
                    features=features_config,
                    conversation_id=conversation_id,
                    system_prompt=system_prompt,
                    current_input=message,
                    current_provider=api_key_obj.provider,
                    legacy_max_history=settings.AGENT_MAX_HISTORY,
                    model_config_id=config.default_model_config_id,
                )
                if prepared_input:
                    system_prompt, history = prepared_input
                    used_context_engine = True
                else:
                    history = await self.conversation_service.get_conversation_history(
                        conversation_id=conversation_id,
                        max_history=settings.AGENT_MAX_HISTORY,
                        current_provider=api_key_obj.provider,
                    )

            # 新会话开场白先拼到内存 history，避免首包前写库+回查。
            is_new_conversation = not await self._conversation_has_messages(conversation_id)
            opening_statement = None
            opening_suggested_questions: List[str] = []
            if is_new_conversation:
                opening_statement, opening_suggested_questions = self.agent_service._get_opening_statement(
                    features_config, True, variables
                )
                if opening_statement:
                    history = self._append_history_message(
                        history,
                        role="assistant",
                        content=opening_statement,
                    )

            # 处理多模态文件
            processed_files = None
            # 仅用于发给 LLM 的用户消息（追加本轮图片清单），不污染入库原文 message
            llm_message = message
            if files:
                multimodal_service = MultimodalService(self.db, model_view)
                fu_config = features_config.get("file_upload", {})
                if hasattr(fu_config, "model_dump"):
                    fu_config = fu_config.model_dump()
                doc_img_recognition = isinstance(fu_config, dict) and fu_config.get("document_image_recognition", False)
                processed_files = await multimodal_service.process_files(
                    files,
                    document_image_recognition=doc_img_recognition,
                    workspace_id=workspace_id,
                    file_upload_config=fu_config if isinstance(fu_config, dict) else None,
                )
                logger.info(f"处理了 {len(processed_files)} 个文件")
                for tool in tools:
                    set_uploaded_files = getattr(tool, "set_uploaded_files", None)
                    if callable(set_uploaded_files):
                        set_uploaded_files(files)
                # 在发给 LLM 的用户消息中列出本轮图片及编号，供模型按需显式触发图片检索
                image_manifest, _ = build_uploaded_images_manifest(files)
                if image_manifest:
                    llm_message = f"{message}\n\n{image_manifest}"
                if doc_img_recognition and Modality.IMAGE in (api_key_obj.input_modalities or []) and any(
                    f.type == FileType.DOCUMENT for f in files
                ):
                    system_prompt += (
                        "\n\n文档文字中可能包含图片位置标记如 [图片 第2页 第1张]。"
                        "对应图片已作为独立视觉输入提供，请结合位置标记和视觉内容理解文档；"
                        "不要在回答中输出任何文件地址、存储路径或内部标识。"
                    )

            # 情绪感知回复：等待识别结果 → 成功则写缓存并注入「固定原则+本轮策略」；失败/未命中则提示词原样不动。
            # 必须在 ToolOrchestrator / LangChainAgent 之前完成。
            # write_cache=memory：记忆关闭时 dispatcher 不派发快写，缓存无消费方，不写避免孤儿 key。
            system_prompt = await apply_emotion_detection(
                system_prompt, emotion_detection, user_message_id,
                app_id=config.app_id, tenant_id=tenant_id, write_cache=memory,
            )

            # 弱模型：用 ReAct prompt 驱动多轮工具调用，将轨迹注入 system_prompt
            features = [str(item) for item in (api_key_obj.features or [])]
            orchestrator_node_executions = []
            use_agent_mode = ModelFeature.FUNCTION_CALL in features
            if not use_agent_mode and tools:
                with memory_stage_capture():
                    system_prompt, orchestrator_node_executions = await ToolOrchestrator.create_and_run(
                        tools=tools,
                        system_prompt=system_prompt,
                        message=message,
                        history=history,
                        model_view=model_view,
                        effective_params=model_parameters,
                        processed_files=processed_files,
                        context_evidence_loader=load_annotation_context,
                    )
                # 把已完成的工具调用步骤作为事件补发给前端
                for step in orchestrator_node_executions:
                    event_type = "tool_error" if step.get("status") == "failed" else "tool_end"
                    memory_stages = []
                    if step.get("node_name") == "long_term_memory":
                        memory_stages = memory_trace.record_weak_tool(step)
                    # 重放的步骤在本 collector 存在之前就已经结束，因此不启动计时
                    # （否则耗时会被算成 ~0ms）。
                    start_payload = apply_tool_event(
                        tool_steps,
                        "tool_start",
                        {
                            "step_id": step.get("step_id"),
                            "name": step.get("node_name"),
                            "input": step.get("input"),
                            "meta": step.get("meta"),
                        },
                        replay=True,
                    )
                    yield f"event: tool_start\ndata: {json.dumps(start_payload, cls=CustomJsonEncoder, ensure_ascii=False)}\n\n"
                    for stage in memory_stages:
                        stage_event = {
                            "step_id": step.get("step_id"),
                            "stage": stage.get("stage"),
                            "status": stage.get("status", "completed"),
                            "data": stage.get("data") or {},
                        }
                        # Stages share the seq of the memory tool call they belong
                        # to: they are sub-steps of one card, so allocating fresh
                        # numbers would shift every later text segment.
                        stage_seq = start_payload.get("seq")
                        if stage_seq is not None:
                            stage_event["seq"] = stage_seq
                        yield f"event: memory_stage\ndata: {json.dumps(stage_event, cls=CustomJsonEncoder, ensure_ascii=False)}\n\n"
                    end_payload = apply_tool_event(
                        tool_steps,
                        event_type,
                        {
                            "step_id": step.get("step_id"),
                            "name": step.get("node_name"),
                            "output": step.get("output"),
                            "error": step.get("error"),
                            "meta": step.get("meta"),
                        },
                    )
                    yield f"event: {event_type}\ndata: {json.dumps(end_payload, cls=CustomJsonEncoder, ensure_ascii=False)}\n\n"
                tools = []

            # 创建 LangChain Agent（远端模式：身份/能力事实取非解密视图，凭据不上送）
            agent = LangChainAgent(
                model_name=api_key_obj.model_name,
                model_view=model_view,
                provider=api_key_obj.provider,
                temperature=model_parameters.get("temperature", 0.7),
                max_tokens=model_parameters.get("max_tokens", 2000),
                system_prompt=system_prompt,
                tools=tools,
                streaming=True,
                deep_thinking=model_parameters.get("deep_thinking", False),
                thinking_budget_tokens=model_parameters.get("thinking_budget_tokens"),
                json_output=model_parameters.get("json_output", False),
                context_query=message,
                context_base_text=system_prompt + "\n" + str(history) + "\n" + message,
                context_evidence_loader=load_annotation_context,
            )

            # 为需要运行时上下文的工具注入上下文
            for t in tools:
                if hasattr(t, 'tool_instance') and hasattr(t.tool_instance, 'set_runtime_context'):
                    t.tool_instance.set_runtime_context(
                        user_id=user_id or "anonymous",
                        conversation_id=str(conversation_id) if conversation_id else None,
                        uploaded_files=processed_files or []
                    )

            _chunk_stream = agent.chat_stream(
                message=llm_message,
                history=history,
                context=None,
                files=processed_files,
            )

            # close() 前预读 ORM 属性，防止 close 后触发 DetachedInstanceError
            _api_key_id = api_key_obj.id
            _api_key_model_name = api_key_obj.model_name
            _api_key_provider = api_key_obj.provider
            # 预读 _release_id，避免 LLM 推理结束后重新获取 DB 连接
            from app.models.app_model import App
            _app_obj = await self._db_get(App, config.app_id)
            _release_id = _app_obj.current_release_id if _app_obj else None
            # LLM 推理期间不再依赖共享 session，提前归还底层连接给连接池。
            await self._release_db_connection()

            # 流式调用 Agent（支持多模态），同时并行启动 TTS
            full_content = ""
            full_reasoning = ""
            total_tokens = 0
            node_executions = []

            text_queue: asyncio.Queue = asyncio.Queue()
            api_key_config = {
                "model_name": api_key_obj.model_name,
                "api_key": api_key_obj.api_key,
                "api_base": api_key_obj.api_base,
                "provider": api_key_obj.provider,
            }
            stream_audio_url, tts_task = await self.agent_service._generate_tts_streaming(
                features_config, api_key_config,
                text_queue=text_queue,
                tenant_id=tenant_id, workspace_id=workspace_id
            )

            capture_memory_stages = True
            _chunk_stream = capture_memory_stage_stream(_chunk_stream)
            async for chunk in _chunk_stream:
                if isinstance(chunk, int):
                    total_tokens = chunk
                elif isinstance(chunk, dict) and chunk.get("type") == "reasoning":
                    full_reasoning += chunk['content']
                    # 思考也是时间线步骤：与正文/工具共用同一 collector 分配 seq，
                    # 每次思考各自成步，不再合并到同一个思考框。
                    _reasoning_payload = apply_reasoning_event(
                        tool_steps, {"content": chunk['content']}
                    )
                    yield f"event: reasoning\ndata: {json.dumps(_reasoning_payload, ensure_ascii=False)}\n\n"
                elif isinstance(chunk, dict) and chunk.get("type") == "node_executions":
                    node_executions = chunk.get("data", [])
                    if capture_memory_stages:
                        memory_trace.reconcile_tools(node_executions)
                    tool_steps.reconcile(node_executions)
                elif isinstance(chunk, dict) and chunk.get("type") == "tool_start":
                    if capture_memory_stages:
                        memory_trace.start_tool(
                            step_id=chunk.get("step_id"),
                            name=chunk.get("name", ""),
                            input_value=chunk.get("input"),
                        )
                    start_payload = apply_tool_event(tool_steps, "tool_start", {
                        "step_id": chunk.get("step_id"),
                        "name": chunk["name"],
                        "input": chunk.get("input"),
                        "meta": chunk.get("meta"),
                    })
                    yield f"event: tool_start\ndata: {json.dumps(start_payload, cls=CustomJsonEncoder, ensure_ascii=False)}\n\n"
                elif (
                    capture_memory_stages
                    and isinstance(chunk, dict)
                    and chunk.get("type") == "memory_stage"
                ):
                    payload = memory_trace.add_stage(step_id=chunk.get("step_id"), stage=chunk)
                    if payload is None:
                        continue
                    stage_event = {"step_id": chunk.get("step_id"), **payload}
                    # Same seq as the memory tool call: stages are sub-steps of
                    # one card, so they must not consume fresh numbers.
                    stage_seq = tool_steps.seq_of(chunk.get("step_id"))
                    if stage_seq is not None:
                        stage_event["seq"] = stage_seq
                    yield f"event: memory_stage\ndata: {json.dumps(stage_event, cls=CustomJsonEncoder, ensure_ascii=False)}\n\n"
                elif isinstance(chunk, dict) and chunk.get("type") == "tool_end":
                    if capture_memory_stages:
                        memory_trace.finish_tool(step_id=chunk.get("step_id"), status="completed")
                    end_payload = apply_tool_event(tool_steps, "tool_end", {
                        "step_id": chunk.get("step_id"),
                        "name": chunk["name"],
                        "output": chunk.get("output"),
                        "meta": chunk.get("meta"),
                    })
                    yield f"event: tool_end\ndata: {json.dumps(end_payload, cls=CustomJsonEncoder, ensure_ascii=False)}\n\n"
                elif isinstance(chunk, dict) and chunk.get("type") == "tool_error":
                    if capture_memory_stages:
                        memory_trace.finish_tool(
                            step_id=chunk.get("step_id"),
                            status="failed",
                            error=chunk.get("error"),
                        )
                    tool_error_payload = apply_tool_event(tool_steps, "tool_error", {
                        "step_id": chunk.get("step_id"),
                        "name": chunk["name"],
                        "error": chunk.get("error"),
                    })
                    yield f"event: tool_error\ndata: {json.dumps(tool_error_payload, cls=CustomJsonEncoder, ensure_ascii=False)}\n\n"
                elif isinstance(chunk, dict) and chunk.get("type") == "agent_log":
                    yield f"event: agent_log\ndata: {json.dumps(chunk, cls=CustomJsonEncoder, ensure_ascii=False)}\n\n"
                elif isinstance(chunk, str):
                    full_content += chunk
                    # `seq` = the text segment this chunk belongs to. Consecutive
                    # chunks share one segment until a tool call interrupts them,
                    # so a token-by-token reply stays a single step.
                    _text_payload = apply_text_event(tool_steps, {"content": chunk})
                    yield f"event: message\ndata: {json.dumps(_text_payload, ensure_ascii=False)}\n\n"
                    if tts_task is not None:
                        await text_queue.put(chunk)
                elif isinstance(chunk, dict):
                    event_type = str(chunk.get("type") or "unknown")
                    yield f"event: {event_type}\ndata: {json.dumps(chunk, ensure_ascii=False)}\n\n"

            if tts_task is not None:
                await text_queue.put(None)

            elapsed_time = time.time() - start_time
            await self._record_api_key_usage(_api_key_id)

            # 发送结束事件（包含 suggested_questions、tts、audio_status、citations）
            end_data: dict = {
                "elapsed_time": elapsed_time,
                "message_length": len(full_content),
                "error": None,
                # 本轮时间线的最后一个 seq（含文本段），前端据此在 end 帧收尾，
                # 不再等“1s 无新增”。
                "last_seq": tool_steps.last_seq(),
                # 最后一轮消息全文，前端可直接用它收尾，不必自己拼 chunk。
                "last_message": tool_steps.last_message(),
            }
            sq_config = features_config.get("suggested_questions_after_answer", {})
            suggested_questions = []
            if isinstance(sq_config, dict) and sq_config.get("enabled"):
                suggested_questions = await self.agent_service._generate_suggested_questions(
                    features_config, full_content,
                    model_view, {}
                )
                end_data["suggested_questions"] = suggested_questions
            end_data["audio_url"] = stream_audio_url
            # 检查TTS是否已完成（非阻塞，不取消任务）
            audio_status = "pending"
            if tts_task is not None and tts_task.done():
                # 任务已完成，检查是否有异常
                try:
                    tts_task.result()
                    audio_status = "completed"
                except Exception as e:
                    logger.warning(f"TTS任务异常: {e}")
                    audio_status = "failed"
            end_data["audio_status"] = audio_status if stream_audio_url else None
            # 过滤 citations（只调用一次）
            filtered_citations = self.agent_service._filter_citations(features_config, citations_collector)
            end_data["citations"] = filtered_citations

            human_meta = {
                "files": [],
                "history_files": {}
            }
            assistant_meta = {
                "model": _api_key_model_name,
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": total_tokens},
                "audio_url": stream_audio_url,
                "citations": filtered_citations,
                "suggested_questions": suggested_questions,
                "reasoning_content": full_reasoning or None
            }
            assistant_meta = merge_memory_trace(
                assistant_meta, memory_trace, tool_steps.seq_of
            )
            assistant_meta = merge_tool_steps(assistant_meta, tool_steps)

            # 长期记忆写入由 conversation_service.add_message → MemoryWriteDispatcher 统一接管，
            # 这里不再触发老的 write_long_term 路径。
            if files:
                local_ids = [f.upload_file_id for f in files
                             if f.transfer_method.value == "local_file" and f.upload_file_id
                             and (not f.name or not f.size)]
                meta_map = await self._fetch_completed_file_metadata(local_ids) if local_ids else {}
                for f in files:
                    name, size = f.name, f.size
                    if f.transfer_method.value == "local_file" and f.upload_file_id and (not name or not size):
                        meta = meta_map.get(str(f.upload_file_id))
                        if meta:
                            name = name or meta.file_name
                            size = size or meta.file_size
                    human_meta["files"].append(serialize_file_reference(f, name=name, size=size))
            if processed_files:
                human_meta["history_files"] = {
                    "content": sanitize_processed_files_for_history(processed_files),
                    "provider": _api_key_provider,
                }

            all_node_executions = [
                strip_memory_trace_transients(node)
                for node in (orchestrator_node_executions + node_executions)
            ]
            if not skip_save:
                from app.services.batch_persist_queue import BatchPersistQueue, PersistTask

                persist_args = {
                    "conversation_id": str(conversation_id),
                    "user_message_id_override": user_message_id,
                    "user_message_content": message,
                    # user 消息接在用户当前所处的 assistant 版本之后，使切换版本时按 parent 隔离后续对话
                    "user_parent_message_id": await self._get_last_current_assistant_id(conversation_id),
                    "files_meta": human_meta.get("files", []),
                    "api_key_model_name": _api_key_model_name,
                    "should_memorize": memory,
                }
                if opening_statement:
                    opening_id = uuid.uuid4()
                    persist_args["is_new_conversation"] = True
                    persist_args["opening_statement"] = opening_statement
                    persist_args["opening_message_id"] = opening_id
                    persist_args["opening_suggested_questions"] = opening_suggested_questions

                # Build StreamResult-alike accumulator for the persist task
                from app.services.chat_context import StreamResult as _StreamResult
                _result = _StreamResult()
                _result.message_id = message_id
                _result.user_message_id = user_message_id
                _result.full_content = full_content
                _result.total_tokens = total_tokens
                _result.full_reasoning = full_reasoning
                _result.suggested_questions = suggested_questions
                _result.citations = filtered_citations
                _result.audio_url = stream_audio_url
                _result.audio_status = audio_status if stream_audio_url else None
                _result.history_files = human_meta.get("history_files")
                _result.assistant_meta = assistant_meta
                persist_args["result"] = _result

                await BatchPersistQueue.enqueue(PersistTask(
                    task_type="save_messages",
                    args=persist_args,
                ))
                save_messages_enqueued = True

                # messages-memory-decoupling Phase 2: 记忆批量派发收敛到公共 helper，
                # 一次 write_batch 分配连续 seq，消除原先双 fire-and-forget 的 seq 颠倒。
                await self.conversation_service.dispatch_memory_pair(
                    conversation_id,
                    user_message={"id": user_message_id, "content": message, "meta_data": human_meta, "should_memorize": memory},
                    assistant_message={"id": message_id, "content": full_content, "meta_data": assistant_meta, "should_memorize": memory},
                    storage_type=storage_type or "neo4j",
                    user_rag_memory_id=user_rag_memory_id or "",
                )

                # Enqueue agent execution after messages so the FK is satisfied
                # within the same batch (messages commit first, then execution).
                await BatchPersistQueue.enqueue(PersistTask(
                    task_type="save_agent_execution",
                    args={
                        "app_id": str(config.app_id),
                        "conversation_id": str(conversation_id),
                        "message_id": str(message_id),
                        "agent_config_id": str(config.id) if config.id else None,
                        "release_id": str(_release_id) if _release_id else None,
                        "steps": all_node_executions,
                        "status": "completed",
                        "started_at_ts": start_time,
                        "elapsed_time": elapsed_time,
                        "token_usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": total_tokens},
                        "meta_data": {"model": _api_key_model_name, "provider": _api_key_provider},
                    },
                ))

                if used_context_engine:
                    await BatchPersistQueue.enqueue(PersistTask(
                        task_type="after_turn",
                        args={
                            "conversation_id": str(conversation_id),
                            "features_config": features_config,
                            "api_key_provider": _api_key_provider,
                            "model_config_id": str(config.default_model_config_id) if config.default_model_config_id else None,
                        },
                    ))
            else:
                async with get_async_db_context() as db:
                    new_msg = Message(
                        id=message_id,
                        conversation_id=conversation_id,
                        role="assistant",
                        content=full_content,
                        version=version,
                        is_current=True,
                        parent_message_id=parent_message_id,
                        meta_data=assistant_meta,
                    )
                    db.add(new_msg)
                    conv = await db.get(Conversation, conversation_id)
                    if conv:
                        conv.message_count += 1
                    await db.commit()
                # assistant 消息已直写成功，标记后异常分支不再入队 save_failed_message，
                # 避免同一 message_id 主键冲突
                save_messages_enqueued = True
                from app.services.batch_persist_queue import BatchPersistQueue, PersistTask
                await BatchPersistQueue.enqueue(PersistTask(
                    task_type="save_agent_execution",
                    args={
                        "app_id": str(config.app_id),
                        "conversation_id": str(conversation_id),
                        "message_id": str(message_id),
                        "agent_config_id": str(config.id) if config.id else None,
                        "release_id": str(_release_id) if _release_id else None,
                        "steps": all_node_executions,
                        "status": "completed",
                        "started_at_ts": start_time,
                        "elapsed_time": elapsed_time,
                        "token_usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": total_tokens},
                        "meta_data": {"model": _api_key_model_name, "provider": _api_key_provider},
                    },
                ))

            yield f"event: end\ndata: {json.dumps(end_data, ensure_ascii=False)}\n\n"

            logger.info(
                "流式聊天完成",
                extra={
                    "conversation_id": str(conversation_id),
                    "elapsed_time": elapsed_time,
                    "message_length": len(full_content)
                }
            )

        except (GeneratorExit, asyncio.CancelledError):
            # 生成器被关闭或任务被取消，正常退出
            logger.debug("流式聊天被中断")
            raise
        except Exception as e:
            # 体验分享的 Agent 流式调用不经过 AgentRunService.run_stream，
            # 因此需要在此统一的异常边界补齐多模态错误分类。
            from app.core.llm_error_handler import classify_multimodal_exception

            debug_id = self.agent_service._build_debug_id()
            public_error = classify_multimodal_exception(e, debug_id=debug_id)
            model_failure = None
            if public_error is not None:
                display_error = public_error["message"]
            elif isinstance(e, BusinessException):
                # 业务异常给的是面向用户的文案，str(e) 会带上内部错误码前缀
                display_error = e.message
            elif isinstance(e, ModelInvokeFailedError):
                # 模型失败按服务侧分级文案展示，诊断串只进错误帧的 error 字段
                model_failure = model_failure_fields(e)
                display_error = model_failure["msg"]
            else:
                from app.i18n.exceptions import get_current_locale
                from error_core.messages import user_message

                # 未知异常不得把 str(e) 写进用户可见内容；诊断保留在
                # meta_data.error 与服务端日志。
                display_error = user_message(
                    BizCode.INTERNAL_ERROR.value, get_current_locale()
                ) or "服务内部错误，请稍后重试"

            if public_error is not None:
                logger.error(
                    "流式聊天多模态输入失败（已安全处理）",
                    extra={
                        "error_type": type(e).__name__,
                        "error_kind": public_error["kind"],
                        "debug_id": debug_id,
                    },
                    exc_info=True,
                )
            else:
                logger.error(f"流式聊天失败: {str(e)}", exc_info=True)

            # 保存失败的消息，使前端可以展示失败状态
            # 注意：如果 save_messages 已经入队，不要再入队 save_failed_message，
            # 否则会因为相同的 message_id 导致 messages 表主键冲突。
            if not save_messages_enqueued:
                try:
                    from app.services.batch_persist_queue import BatchPersistQueue, PersistTask
                    await BatchPersistQueue.enqueue(PersistTask(
                        task_type="save_failed_message",
                        args={
                            "conversation_id": str(conversation_id) if 'conversation_id' in locals() else "",
                            "user_message_id": str(user_message_id) if 'user_message_id' in locals() else str(uuid.uuid4()),
                            "message_id": str(message_id) if 'message_id' in locals() else str(uuid.uuid4()),
                            "user_message_content": message if 'message' in locals() else "",
                            "files_meta": [],
                            "error_message": display_error,
                            "error_detail": str(e)[:2000],
                        },
                    ))
                except Exception:
                    pass
            # 失败场景也改成尾部一次写，避免依赖首包前 execution。
            try:
                from app.services.batch_persist_queue import BatchPersistQueue, PersistTask
                await BatchPersistQueue.enqueue(PersistTask(
                    task_type="save_agent_execution",
                    args={
                        "app_id": str(config.app_id),
                        "conversation_id": str(conversation_id),
                        "message_id": None,
                        "agent_config_id": str(config.id) if config.id else None,
                        "release_id": None,
                        "steps": node_executions if 'node_executions' in locals() else [],
                        "status": "failed",
                        "started_at_ts": start_time,
                        "elapsed_time": time.time() - start_time,
                        "error_message": str(e)[:2000],
                        "meta_data": {
                            "model": _api_key_model_name if '_api_key_model_name' in locals() else None,
                            "provider": _api_key_provider if '_api_key_provider' in locals() else None,
                        },
                    },
                ))
            except Exception:
                pass  # 保存失败不影响错误事件发送
            if model_failure is not None:
                # 模型失败先发统一错误帧（code/msg/error/retryable），再补旧格式 end 帧。
                yield "event: error\ndata: " + json.dumps(
                    error_frame(
                        code=model_failure["code"],
                        msg=model_failure["msg"],
                        error=model_failure["error"],
                        retryable=model_failure["retryable"],
                        attempts=model_failure["attempts"],
                        channel_id=model_failure["channel_id"],
                    ),
                    ensure_ascii=False,
                ) + "\n\n"
            # 保持体验分享页面既有的 end/error 字符串契约，避免前端出现对象渲染问题。
            yield f"event: end\ndata: {json.dumps({'error': display_error}, ensure_ascii=False)}\n\n"

    @staticmethod
    def _format_sse_chunk(chunk: dict) -> str:
        """Format a dict chunk as an SSE event string."""
        event_type = str(chunk.get("type") or "unknown")
        return f"event: {event_type}\ndata: {json.dumps(chunk, ensure_ascii=False)}\n\n"

    def _build_failure_display(self, e: Exception) -> tuple[str, str]:
        """User-facing message for content plus the truncated diagnostic."""
        from app.core.llm_error_handler import classify_multimodal_exception
        from app.i18n.exceptions import get_current_locale
        from error_core.messages import user_message

        public_error = classify_multimodal_exception(
            e, debug_id=self.agent_service._build_debug_id()
        )
        if public_error is not None:
            display = public_error["message"]
        elif isinstance(e, BusinessException):
            display = e.message
        else:
            # Unknown failures must not leak str(e) into user-facing content;
            # the diagnostic stays in meta_data.error and the server logs.
            display = user_message(
                BizCode.INTERNAL_ERROR.value, get_current_locale()
            ) or "服务内部错误，请稍后重试"
        return display, str(e)[:2000]

    def _unified_error_frame(
            self,
            exc: Exception,
            *,
            msg: Optional[str] = None,
            detail: Optional[str] = None,
    ) -> str:
        """Build a unified SSE error frame: msg for users, error for diagnosis."""
        from app.core.workflow.error_info import workflow_error_info

        info = workflow_error_info(exc)
        frame = {
            "code": info["code"],
            "msg": msg or info["msg"],
            "error": detail or info["error"],
            "message": detail or info["error"],
            "retryable": info["retryable"],
            "time": int(time.time() * 1000),
        }
        return f"event: error\ndata: {json.dumps(frame, ensure_ascii=False)}\n\n"

    @bind_usage("app", "config.app_id")
    async def multi_agent_chat(
            self,
            message: str,
            conversation_id: uuid.UUID,
            config: MultiAgentConfig,
            user_id: Optional[str] = None,
            variables: Optional[Dict[str, Any]] = None,
            web_search: bool = False,
            memory: bool = True,
            storage_type: Optional[str] = None,
            user_rag_memory_id: Optional[str] = None,
            thinking: bool = False,
            files: Optional[List[FileInput]] = None,
            source: str = HitLogSource.EXTERNAL,
    ) -> Dict[str, Any]:
        """多 Agent 聊天（非流式）。"""

        start_time = time.time()
        user_message_id = uuid.uuid4()
        # S1 轮次锚点：预生成 assistant 消息 ID，master 执行记录据此关联本轮消息，
        # 日志详情按消息挂载节点不依赖时序吸附（多轮场景吸附会分散到别的消息）。
        message_id = uuid.uuid4()
        actual_config_id = None
        config_id = actual_config_id

        if variables is None:
            variables = {}

        # 标注命中（按 app_id 取 AppAnnotationSetting；未配置/未启用直接返回 None，老集群无影响）。
        # 命中则不进编排器，直接落库返回标注答案（与 Agent 应用一致）。
        _annotation_hit = await self._cluster_annotation_hit(
            config, message, conversation_id, message_id, user_message_id, source=source
        )
        if _annotation_hit is not None:
            return {
                "conversation_id": conversation_id,
                "message": _annotation_hit["answer"],
                "message_id": str(message_id),
                "user_message_id": str(user_message_id),
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                "elapsed_time": time.time() - start_time,
            }

        # 2. 创建编排器
        orchestrator = await MultiAgentOrchestrator.create(self.db, config)

        # 新会话开场白（features.opening_statement 开启才查库；老集群 features 为空，零开销）
        opening_statement, opening_suggested_questions = await self._resolve_cluster_opening(
            orchestrator, conversation_id, variables
        )
        if self._uses_async_session():
            await end_read_transaction(self.db, "multi_agent_chat.prepare")

        # 3. 执行任务
        result = await orchestrator.execute(
            message=message,
            conversation_id=conversation_id,
            user_id=user_id,
            variables=variables,
            use_llm_routing=True,  # 默认启用 LLM 路由
            web_search=web_search,  # 网络搜索参数
            memory=memory,  # 记忆功能参数
            # S5：这两个参数此前在非流式入口被丢弃（协作模式因此拿不到存储/记忆上下文）
            storage_type=storage_type,
            user_rag_memory_id=user_rag_memory_id,
            message_id=message_id,
            thinking=thinking,
            opening_statement=opening_statement,
            files=files or None,  # 附件（缺省空 = 旧行为）
            user_message_id=user_message_id,  # 情绪感知缓存键（features.emotion_reply 开启才用）
        )

        elapsed_time = time.time() - start_time

        # 新会话开场白作为第一条 assistant 消息先落库（与 Agent 非流式一致）
        if opening_statement:
            await self.conversation_service.add_message_async(
                conversation_id=conversation_id,
                role="assistant",
                content=opening_statement,
                meta_data={"suggested_questions": opening_suggested_questions},
            )

        # 保存消息
        # 附件落库（与 Agent 应用一致）；无 files 时不传 meta_data，老集群落库不变
        _user_meta_kwargs: Dict[str, Any] = {}
        _user_meta: Dict[str, Any] = {}
        if files:
            _files_meta, _history_files = await self._build_cluster_files_persist(files, orchestrator)
            _user_meta = {"files": _files_meta}
            if _history_files:
                _user_meta["history_files"] = _history_files
        # 本轮变量值随 user 消息落库，重新生成时回读（无变量不加键，老集群落库不变）
        if variables:
            _user_meta.setdefault("files", [])
            _user_meta["variables"] = variables
        if _user_meta:
            _user_meta_kwargs["meta_data"] = _user_meta
        # user 消息接在用户当前所处的 assistant 版本之后（须在本轮消息写入前查询）
        _user_parent_id = await self._get_last_current_assistant_id(conversation_id)
        await self.conversation_service.add_message_async(
            message_id=user_message_id,
            conversation_id=conversation_id,
            role="user",
            content=message,
            parent_message_id=_user_parent_id,
            **_user_meta_kwargs,
        )

        # 对话能力附加字段（建议问题/引用/语音）：仅对应 features 开启时 result 才带这些键，
        # 老集群 _cluster_extras 为空，落库与返回均不变
        _cluster_extras: Dict[str, Any] = {
            _k: result[_k]
            for _k in ("suggested_questions", "citations", "audio_url", "audio_status")
            if _k in result
        }
        ai_message = await self.conversation_service.add_message_async(
            message_id=message_id,
            conversation_id=conversation_id,
            role="assistant",
            content=result.get("message", ""),
            meta_data={
                "mode": result.get("mode"),
                "elapsed_time": result.get("elapsed_time"),
                "usage": result.get("usage", {
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0
                }),
                **_cluster_extras,
            }
        )

        # 上下文引擎 after_turn（仅本轮实际走了 features.context_engine 才入队；老集群恒为 None）
        _ctx_after_turn = orchestrator.context_engine_after_turn_args(conversation_id)
        if _ctx_after_turn:
            try:
                from app.services.batch_persist_queue import BatchPersistQueue, PersistTask
                await BatchPersistQueue.enqueue(PersistTask(task_type="after_turn", args=_ctx_after_turn))
            except Exception as e:
                logger.warning("入队 context_engine after_turn 失败（不影响对话）", extra={"error": str(e)})

        # S1 轮次锚点：消息落库后回填 master 执行记录的 message_id（幂等），
        # 使日志详情精确按本轮 assistant 消息挂载节点。
        _master_execution_id = getattr(orchestrator, "current_execution_id", None)
        if _master_execution_id is not None:
            try:
                from app.services.batch_persist_queue import BatchPersistQueue, PersistTask
                await BatchPersistQueue.enqueue(PersistTask(
                    task_type="link_agent_execution_message",
                    args={
                        "execution_id": str(_master_execution_id),
                        "message_id": str(message_id),
                    },
                ))
            except Exception as e:
                logger.warning("回填主执行记录 message_id 失败（不影响对话）", extra={"error": str(e)})

        return {
            "conversation_id": conversation_id,
            "message": result.get("message", ""),
            "message_id": str(ai_message.id),
            "user_message_id": str(user_message_id),
            # S4：非流式返回真实 usage（orchestrator execute() 已改账本口径），
            # 不再恒 0。
            "usage": result.get("usage", {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0
            }),
            "elapsed_time": elapsed_time,
            # 建议问题 / 引用 / 语音：仅对应 features 开启时 orchestrator 才会带这些键，老集群返回不变
            **{k: result[k] for k in ("suggested_questions", "citations", "audio_url", "audio_status") if k in result},
        }

    @bind_usage("app", "config.app_id")
    async def multi_agent_chat_stream(
            self,
            message: str,
            conversation_id: uuid.UUID,
            config: MultiAgentConfig,
            user_id: Optional[str] = None,
            variables: Optional[Dict[str, Any]] = None,
            web_search: bool = False,
            memory: bool = True,
            storage_type: Optional[str] = None,
            user_rag_memory_id: Optional[str] = None,
            thinking: bool = False,
            files: Optional[List[FileInput]] = None,
            source: str = HitLogSource.EXTERNAL,
    ) -> AsyncGenerator[str, None]:
        """多 Agent 聊天（流式）——并发闸门外壳。

        单请求在准备阶段会同时持有共享 session 连接并另开独立连接，高并发下会互相等待
        直到 QueuePool 超时。这里限制同时进行的请求数，超出的排队（排队期间不占 DB 连接）。
        """
        gate = get_multi_agent_stream_gate()
        if not await gate.acquire():
            yield self._unified_error_frame(
                BusinessException(BUSY_MESSAGE, BizCode.SERVICE_UNAVAILABLE)
            )
            return
        try:
            async with aclosing(self._multi_agent_chat_stream_impl(
                    message=message,
                    conversation_id=conversation_id,
                    config=config,
                    user_id=user_id,
                    variables=variables,
                    web_search=web_search,
                    memory=memory,
                    storage_type=storage_type,
                    user_rag_memory_id=user_rag_memory_id,
                    thinking=thinking,
                    files=files,
                    source=source,
            )) as stream:
                async for event in stream:
                    yield event
        finally:
            gate.release()

    async def _multi_agent_chat_stream_impl(
            self,
            message: str,
            conversation_id: uuid.UUID,
            config: MultiAgentConfig,
            user_id: Optional[str] = None,
            variables: Optional[Dict[str, Any]] = None,
            web_search: bool = False,
            memory: bool = True,
            storage_type: Optional[str] = None,
            user_rag_memory_id: Optional[str] = None,
            thinking: bool = False,
            files: Optional[List[FileInput]] = None,
            source: str = HitLogSource.EXTERNAL,
    ) -> AsyncGenerator[str, None]:
        """多 Agent 聊天（流式）实现。"""

        start_time = time.time()

        if variables is None:
            variables = {}

        save_messages_enqueued = False

        try:
            message_id = uuid.uuid4()
            user_message_id = uuid.uuid4()
            # 发送开始事件
            yield f"event: start\ndata: {json.dumps({'conversation_id': str(conversation_id), 'message_id': str(message_id), 'user_message_id': str(user_message_id)}, ensure_ascii=False)}\n\n"

            full_content = ""
            full_reasoning = ""
            total_tokens = 0
            # 编排器内部捕获异常后只发 error 帧不抛出：记下统一错误帧，本轮按
            # failed 落库（content=用户可读 msg，meta.error=诊断），否则日志 content 为空。
            _stream_failure: Optional[Dict[str, Any]] = None
            # 带 Agent 归属的 error 帧先记下；若整轮没有任何主气泡正文再升级为失败。
            _last_error_frame: Optional[Dict[str, Any]] = None
            # end 事件携带的对话能力附加字段（建议问题/引用/语音）；features 未开启时为空
            end_extras: Dict[str, Any] = {}
            # end 事件先扣住，等落库入队完成后再下发：客户端收到 end 即断开会取消本生成器，
            # 取消态下的 DB 查询/入队会被反复打断，连接以脏状态留在池里、消息也会丢。
            held_end_event: Optional[str] = None
            # 主管自身的工具调用（子 Agent 的工具到不了这条流），按到达顺序收集，
            # 保证刷新后时间线与流式时一致。
            tool_steps = ToolStepCollector()

            # 标注命中（未配置/未启用标注返回 None，老集群无影响）；命中则不进编排器，
            # 直接落库并下发 message/end（与 Agent 应用一致）。
            _annotation_hit = await self._cluster_annotation_hit(
                config, message, conversation_id, message_id, user_message_id,
                storage_type=storage_type, user_rag_memory_id=user_rag_memory_id, source=source,
            )
            if _annotation_hit is not None:
                _answer = _annotation_hit["answer"]
                yield f"event: message\ndata: {json.dumps({'content': _answer, 'conversation_id': str(conversation_id)}, ensure_ascii=False)}\n\n"
                yield f"event: end\ndata: {json.dumps({'elapsed_time': time.time() - start_time, 'conversation_id': str(conversation_id), 'message_id': str(message_id), 'message_length': len(_answer), 'usage': {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}, 'last_seq': tool_steps.last_seq(), 'last_message': {'seq': None, 'content': _answer}}, ensure_ascii=False)}\n\n"
                return

            # 2. 创建编排器
            orchestrator = await MultiAgentOrchestrator.create(self.db, config)

            # 新会话开场白（features.opening_statement 开启才查库；老集群 features 为空，零开销）
            opening_statement, opening_suggested_questions = await self._resolve_cluster_opening(
                orchestrator, conversation_id, variables
            )
            # 准备阶段的读库已完成：先结束共享 session 的事务把连接还给池，
            # 后续长时间的路由/子 Agent/LLM 等待不再占着它（再用时自动开新事务）
            await end_read_transaction(self.db, "multi_agent_chat_stream.prepare")

            # 3. 流式执行任务
            # message_id 下传：主执行记录据此带上本轮 assistant message_id，
            # 日志详情无需再依赖"时序就近"兜底即可把子 Agent 节点挂到该消息下。
            async for event in orchestrator.execute_stream(
                    message=message,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    variables=variables,
                    use_llm_routing=True,
                    web_search=web_search,  # 网络搜索参数
                    memory=memory,  # 记忆功能参数
                    storage_type=storage_type,
                    user_rag_memory_id=user_rag_memory_id,
                    message_id=message_id,
                    thinking=thinking,
                    opening_statement=opening_statement,
                    files=files or None,
                    user_message_id=user_message_id,  # 情绪感知缓存键（features.emotion_reply 开启才用）
            ):
                # S4：不再拦截 sub_usage 字符串累加 token —— orchestrator 内建
                # per-turn 账本（routing/sub/merge 分层）在 end 事件统一发布
                # usage（唯一权威口径），本层从 end 读取后落库。
                _event_name = ""
                if event.startswith("event:"):
                    _event_name = event[6:].split("\n", 1)[0].strip()

                # 本层已发统一 start（含 conversation_id/message_id/
                # user_message_id，标注命中分支也只有这一个 start）；
                # 编排器的 start 仅多带 mode，透传会让客户端收到两个 start。
                if _event_name == "start":
                    continue

                if _event_name == "end" and "data:" in event:
                    try:
                        data_line = event.split("data: ", 1)[1].strip()
                        data = json.loads(data_line)
                        total_tokens = int((data.get("usage") or {}).get("total_tokens") or 0)
                        # 对话能力附加字段（仅对应 features 开启时 end 才带这些键）
                        for _k in ("suggested_questions", "citations", "audio_url", "audio_status"):
                            if _k in data:
                                end_extras[_k] = data[_k]
                    except:
                        pass

                if _event_name == "error" and "data:" in event:
                    try:
                        _error_payload = json.loads(event.split("data: ", 1)[1].strip())
                    except Exception:
                        _error_payload = None
                    # 带 Agent 归属的 error 帧只标记子 Agent 区块失败（与前端
                    # hasAgentOwner 同口径），轮末仍可能正常收尾；只有集群级 error
                    #（无归属字段）才把本轮按 failed 落库。
                    if _error_payload is not None:
                        if any(
                            _k in _error_payload
                            for _k in (
                                "execution_id", "parent_execution_id",
                                "orchestration_mode", "agent_id", "agent_name",
                            )
                        ):
                            _last_error_frame = _error_payload
                        else:
                            _stream_failure = _error_payload

                if _event_name == "end":
                    held_end_event = event
                elif _event_name == "reasoning" and "data:" in event:
                    # 思考也是集群时间线步骤：编排器每次主管思考发一帧，这里分配 seq
                    # （与正文/工具/Agent 共用一个 collector）并累加思考全文供落库。
                    try:
                        _payload = json.loads(event.split("data: ", 1)[1].strip())
                    except Exception:
                        yield event
                    else:
                        if any(
                            _k in _payload
                            for _k in (
                                "execution_id", "parent_execution_id",
                                "orchestration_mode", "agent_id", "agent_name",
                            )
                        ):
                            yield event
                        else:
                            full_reasoning += str(_payload.get("content") or "")
                            _reduced = apply_reasoning_event(tool_steps, _payload)
                            yield f"event: reasoning\ndata: {json.dumps(_reduced, cls=CustomJsonEncoder, ensure_ascii=False)}\n\n"
                elif _event_name in _TOOL_EVENT_NAMES and "data:" in event:
                    # 解析 → 归约 → 重发：payload 必须先带上 `seq`（终态事件还有
                    # `duration_ms`）才能离开本层，所以这里是重组帧而不是直接转发。
                    try:
                        _payload = json.loads(event.split("data: ", 1)[1].strip())
                    except Exception:
                        yield event
                    else:
                        _reduced = apply_tool_event(tool_steps, _event_name, _payload)
                        yield f"event: {_event_name}\ndata: {json.dumps(_reduced, cls=CustomJsonEncoder, ensure_ascii=False)}\n\n"
                elif _event_name == "message" and "data:" in event:
                    # 正文同样重组帧：`seq` 标记本 chunk 所属的文本段，客户端据此把
                    # 正文与工具步骤交错排布。正文只在这里累加，且只认集群级的
                    # `message` 事件：子 Agent 的正文走 `sub_agent_message`（已在各自
                    # 区块展示），若一并累加，落库正文会比界面多一份，刷新后主气泡
                    # 变长。本层收集口径与 orchestrator 的 message 事件发布一一对应
                    #（supervisor=merge 输出，supervisor_loop=主管 ReAct 正文，
                    # collaboration=handoffs 主回复）。
                    try:
                        _payload = json.loads(event.split("data: ", 1)[1].strip())
                    except Exception:
                        yield event
                    else:
                        _reduced = apply_text_event(tool_steps, _payload)
                        if "content" in _reduced:
                            full_content += _reduced["content"]
                        yield f"event: message\ndata: {json.dumps(_reduced, cls=CustomJsonEncoder, ensure_ascii=False)}\n\n"
                elif _event_name in _AGENT_STEP_EVENTS and "data:" in event:
                    # 主管派发子 Agent 是本轮的一个步骤，与工具调用同构：带上 `seq`
                    # 后客户端才能把这张 Agent 卡片卡在前后两段正文之间，而不是把
                    # 所有卡片堆到正文上方。只改这两帧，子 Agent 自己的事件不动。
                    try:
                        _payload = json.loads(event.split("data: ", 1)[1].strip())
                    except Exception:
                        yield event
                    else:
                        _reduced = apply_agent_event(tool_steps, _event_name, _payload)
                        yield f"event: {_event_name}\ndata: {json.dumps(_reduced, cls=CustomJsonEncoder, ensure_ascii=False)}\n\n"
                else:
                    yield event

            elapsed_time = time.time() - start_time

            # 子 Agent 失败且本轮没有任何主气泡正文（如协作模式首个 Agent 即失败）：
            # 空正文按 failed 落库，content 用该错误帧的 msg。
            if (
                _stream_failure is None
                and _last_error_frame is not None
                and not full_content.strip()
            ):
                _stream_failure = _last_error_frame

            if _stream_failure is not None:
                from app.i18n.exceptions import get_current_locale
                from error_core.messages import user_message
                full_content = (
                    _stream_failure.get("msg")
                    or user_message(BizCode.INTERNAL_ERROR.value, get_current_locale())
                    or "服务内部错误，请稍后重试"
                )

            # Enqueue async batch persist
            # S3 落库收口：本入口（应用编排侧）是唯一的落库层——落库内容为
            # full_content（orchestrator message 事件序列 = 前端主气泡的最终
            # 展示内容），经 BatchPersistQueue 统一写入；MultiAgentService/
            # SharedChatService 不再各自拼内容直存（同轮多条 assistant 的根因）。
            # supervisor 单 Agent 透传场景的 message 事件即子 Agent 输出本身，
            # 落库与展示同一口径，"长会话返回值不是最终内容"由此消除。
            from app.services.batch_persist_queue import BatchPersistQueue, PersistTask
            from app.services.chat_context import StreamResult as _StreamResult
            _result = _StreamResult()
            _result.message_id = message_id
            _result.user_message_id = user_message_id
            _result.full_content = full_content
            _result.full_reasoning = full_reasoning
            _result.total_tokens = total_tokens
            _result.assistant_meta = merge_tool_steps({
                "elapsed_time": elapsed_time,
                "mode": getattr(orchestrator, "_normalized_mode", None),
                "merge_mode_actual": getattr(orchestrator, "_merge_mode_actual", None),
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": total_tokens},
            }, tool_steps)
            _persist_args = {
                "conversation_id": str(conversation_id),
                "result": _result,
                "user_message_id_override": user_message_id,
                "user_message_content": message,
                # user 消息接在用户当前所处的 assistant 版本之后，使切换版本时按 parent 隔离后续对话
                "user_parent_message_id": await self._get_last_current_assistant_id(conversation_id),
                "should_memorize": orchestrator.cluster_memory_enabled(),
            }
            if _stream_failure is not None:
                # content=msg、meta.error=诊断，与 Agent/工作流失败轮口径一致
                _result.assistant_meta["error"] = _stream_failure.get("error") or ""
                _persist_args["assistant_status"] = "failed"
            # 本轮变量值随 user 消息落库，重新生成时回读（无变量不加键，老集群落库不变）
            if variables:
                _persist_args["variables_meta"] = variables
            # 新会话开场白落库（与 Agent 应用一致）；无开场白时不加任何新键，老集群落库不变
            if opening_statement:
                _persist_args["is_new_conversation"] = True
                _persist_args["opening_statement"] = opening_statement
                _persist_args["opening_message_id"] = uuid.uuid4()
                _persist_args["opening_suggested_questions"] = opening_suggested_questions
            # 附件落库（与 Agent 应用一致）；无 files 时不加任何新键，老集群落库不变
            if files:
                _files_meta, _history_files = await self._build_cluster_files_persist(files, orchestrator)
                _persist_args["files_meta"] = _files_meta
                if _history_files:
                    _result.history_files = _history_files
            # 建议问题 / 引用 / 语音落库（与 Agent 应用一致）；对应 features 未开启时 end_extras 为空，不写任何字段
            if end_extras:
                if "suggested_questions" in end_extras:
                    _result.suggested_questions = end_extras.get("suggested_questions") or []
                if "citations" in end_extras:
                    _result.citations = end_extras.get("citations") or []
                if end_extras.get("audio_url"):
                    _result.audio_url = end_extras.get("audio_url")
                    _result.audio_status = end_extras.get("audio_status")
            await BatchPersistQueue.enqueue(PersistTask(
                task_type="save_messages",
                args=_persist_args,
            ))
            save_messages_enqueued = True

            # context_engine 轮后摘要（仅本轮实际走了上下文引擎才有参数；老集群恒为 None，不入队）
            _ctx_after_args = orchestrator.context_engine_after_turn_args(conversation_id)
            if _ctx_after_args:
                await BatchPersistQueue.enqueue(PersistTask(task_type="after_turn", args=_ctx_after_args))

            # 主执行记录的 message_id 回填：记录在流式开始时就已创建（子 Agent 记录
            # 需要它作为 parent 外键），当时本轮 assistant message 还没落库，写 message_id
            # 会 FK 违例。这里登记在 save_messages 之后，由 persist 队列在消息提交后回填，
            # 使日志详情能精确按 message 挂载节点（而不是靠时序就近兜底）。
            _master_execution_id = getattr(orchestrator, "current_execution_id", None)
            if _master_execution_id is not None:
                await BatchPersistQueue.enqueue(PersistTask(
                    task_type="link_agent_execution_message",
                    args={
                        "execution_id": str(_master_execution_id),
                        "message_id": str(message_id),
                    },
                ))

            logger.info(
                "多 Agent 流式聊天完成",
                extra={
                    "conversation_id": str(conversation_id),
                    "elapsed_time": elapsed_time,
                    "message_length": len(full_content)
                }
            )

            # 落库已入队，最后再下发 end
            # `last_seq` 在释放时才补齐：这个值只有整轮消费完才是最终值。
            if held_end_event is not None:
                try:
                    _held_data = json.loads(held_end_event.split("data: ", 1)[1].strip())
                except Exception:
                    yield held_end_event
                else:
                    _held_data["last_seq"] = tool_steps.last_seq()
                    _held_data["last_message"] = tool_steps.last_message()
                    yield f"event: end\ndata: {json.dumps(_held_data, ensure_ascii=False)}\n\n"

        except (GeneratorExit, asyncio.CancelledError):
            # 生成器被关闭或任务被取消，正常退出
            logger.debug("多 Agent 流式聊天被中断")
            raise
        except Exception as e:
            logger.error(f"多 Agent 流式聊天失败: {str(e)}", exc_info=True)
            display_error, error_detail = self._build_failure_display(e)
            # 如果 save_messages 已经入队，不要再入队 save_failed_message，
            # 否则会因为相同的 message_id 导致 messages 表主键冲突。
            if not save_messages_enqueued:
                try:
                    from app.services.batch_persist_queue import BatchPersistQueue, PersistTask
                    await BatchPersistQueue.enqueue(PersistTask(
                        task_type="save_failed_message",
                        args={
                            "conversation_id": str(conversation_id) if 'conversation_id' in locals() else "",
                            "user_message_id": str(user_message_id) if 'user_message_id' in locals() else str(uuid.uuid4()),
                            "message_id": str(message_id) if 'message_id' in locals() else str(uuid.uuid4()),
                            "user_message_content": message if 'message' in locals() else "",
                            "files_meta": [],
                            "error_message": display_error,
                            "error_detail": error_detail,
                        },
                    ))
                except Exception:
                    pass
            # 模型失败帧还包含尝试次数和通道信息。
            if isinstance(e, ModelInvokeFailedError):
                failure = model_failure_fields(e)
                yield "event: error\ndata: " + json.dumps(
                    error_frame(
                        code=failure["code"],
                        msg=failure["msg"],
                        error=failure["error"],
                        retryable=failure["retryable"],
                        attempts=failure["attempts"],
                        channel_id=failure["channel_id"],
                    ),
                    ensure_ascii=False,
                ) + "\n\n"
            else:
                yield self._unified_error_frame(e, msg=display_error, detail=error_detail)

    async def workflow_chat(
            self,
            message: Optional[str],
            conversation_id: Optional[uuid.UUID],
            config: WorkflowConfig,
            app_id: uuid.UUID,
            release_id: uuid.UUID,
            workspace_id: uuid.UUID,
            files: Optional[List[FileInput]] = None,
            user_id: Optional[str] = None,
            variables: Optional[Dict[str, Any]] = None,
            web_search: bool = False,
            memory: bool = True,
            storage_type: Optional[str] = None,
            user_rag_memory_id: Optional[str] = None,
            source: str = "",
    ) -> Dict[str, Any]:
        """聊天（非流式）"""
        payload = DraftRunRequest(
            message=message,
            variables=variables,
            conversation_id=str(conversation_id) if conversation_id else None,
            stream=True,
            user_id=user_id,
            files=files
        )
        if self._uses_async_session():
            await end_read_transaction(self.db, "workflow_chat.before_run")
        return await self.workflow_service.run(
            app_id=app_id,
            payload=payload,
            config=config,
            workspace_id=workspace_id,
            release_id=release_id,
            source=source,
            prepared_memory_storage_type=storage_type,
            prepared_user_rag_memory_id=user_rag_memory_id,
        )

    async def workflow_chat_stream(
            self,
            message: Optional[str],
            conversation_id: Optional[uuid.UUID],
            config: WorkflowConfig,
            app_id: uuid.UUID,
            release_id: uuid.UUID,
            workspace_id: uuid.UUID,
            user_id: str = None,
            variables: Optional[Dict[str, Any]] = None,
            files: Optional[List[FileInput]] = None,
            web_search: bool = False,
            memory: bool = True,
            storage_type: Optional[str] = None,
            user_rag_memory_id: Optional[str] = None,
            public=False,
            source: str = "",

    ) -> AsyncGenerator[dict, None]:
        """聊天（流式）"""
        payload = DraftRunRequest(
            message=message,
            variables=variables,
            conversation_id=str(conversation_id) if conversation_id else None,
            stream=True,
            user_id=user_id,
            files=files
        )
        async for event in self.workflow_service.run_stream(
                app_id=app_id,
                payload=payload,
                config=config,
                workspace_id=workspace_id,
                release_id=release_id,
                public=public,
                source=source,
                prepared_memory_storage_type=storage_type,
                prepared_user_rag_memory_id=user_rag_memory_id,
        ):
            yield event

    async def workflow_resume_intervention_stream(
            self,
            execution_id: str,
            app_id: uuid.UUID,
            node_id: str,
            action_id: str,
            form_data: Optional[Dict[str, Any]] = None,
            public: bool = False,
    ) -> AsyncGenerator[dict, None]:
        """Resume a waiting-human workflow via SSE stream (page refresh case)."""
        async for event in self.workflow_service.resume_intervention_stream(
            execution_id=execution_id,
            app_id=app_id,
            node_id=node_id,
            action_id=action_id,
            form_data=form_data,
            public=public,
        ):
            yield event

    # ==================== 重新生成功能 ====================

    def _locate_or_restore_parent_user_message(self, original_msg: "Message") -> "Message":
        """定位原 assistant 消息对应的父 user 消息。

        查找顺序：
        1. 优先用已回填的 parent_message_id（若其指向的消息非 user，视为脏数据忽略）；
        2. 否则回溯同会话 created_at 早于或等于原消息的最近一条 user 消息
           （不按 is_deleted 过滤，因为该消息即使已被删除仍是本轮实际提问；
           用 <= 而非 < 是为了兼容 user/assistant 同毫秒入库的边界场景）；
        3. 仍找不到时再放宽到本会话内最近一条 user 消息（兜底，覆盖
           created_at 顺序异常的脏数据）。

        若最终定位到的父消息已被逻辑删除（用户重新生成前误删了原提问），自动恢复
        （is_deleted 置回 False）后继续，而非直接抛"无法找到原始用户消息"——
        避免误删提问导致该轮回复彻底无法重新生成。
        """
        from sqlalchemy import select
        parent_msg = None
        if original_msg.parent_message_id:
            candidate = self.db.get(Message, original_msg.parent_message_id)
            if candidate and candidate.role == "user":
                parent_msg = candidate
        if not parent_msg:
            parent_msg = self.db.scalars(
                select(Message)
                .where(
                    Message.conversation_id == original_msg.conversation_id,
                    Message.role == "user",
                    Message.created_at <= original_msg.created_at,
                )
                .order_by(Message.created_at.desc())
                .limit(1)
            ).first()
        if not parent_msg:
            # 兜底：同会话内最近一条 user 消息（不论时间顺序），覆盖 created_at 异常的脏数据
            parent_msg = self.db.scalars(
                select(Message)
                .where(
                    Message.conversation_id == original_msg.conversation_id,
                    Message.role == "user",
                )
                .order_by(Message.created_at.desc())
                .limit(1)
            ).first()
        if not parent_msg:
            raise BusinessException("无法找到原始用户消息", BizCode.NOT_FOUND)
        # 回填 parent_message_id 便于后续版本化关联
        if original_msg.parent_message_id != parent_msg.id:
            original_msg.parent_message_id = parent_msg.id
            self.db.commit()
        if parent_msg.is_deleted:
            parent_msg.is_deleted = False
            self.db.commit()
            logger.info(
                "重新生成时自动恢复被删除的父 user 消息",
                extra={
                    "parent_message_id": str(parent_msg.id),
                    "assistant_message_id": str(original_msg.id),
                    "conversation_id": str(original_msg.conversation_id),
                },
            )
        return parent_msg

    async def regenerate(
            self,
            message_id: uuid.UUID,
            config,
            workspace_id: uuid.UUID,
            user_id: str,
            variables: Optional[Dict[str, Any]] = None,
            web_search: bool = False,
            memory: bool = True,
            storage_type: Optional[str] = None,
            user_rag_memory_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """重新生成回复（非流式，多版本支持）

        Args:
            message_id: 原 AI 回复的消息ID
            config: AgentConfig
            workspace_id: 工作空间ID
            user_id: 用户ID
            variables: 变量参数
            web_search: 是否启用网络搜索
            memory: 是否启用长期记忆
            storage_type: 存储类型
            user_rag_memory_id: RAG 记忆ID

        Returns:
            Dict: 包含新消息ID、内容、版本号等
        """
        # 1. 获取原消息
        original_msg = self.db.get(Message, message_id)
        if not original_msg or original_msg.role != "assistant":
            raise BusinessException("只能重新生成 AI 回复", BizCode.BAD_REQUEST)
        if original_msg.is_deleted:
            raise BusinessException("消息已被删除", BizCode.BAD_REQUEST)

        # 2. 获取父用户消息（找不到已回填的 parent_message_id 时按 created_at 回溯；
        # 若定位到的父消息已被逻辑删除则自动恢复，见 _locate_or_restore_parent_user_message）
        parent_msg = self._locate_or_restore_parent_user_message(original_msg)
        parent_msg_id = parent_msg.id

        user_message_content = parent_msg.content if parent_msg else ""

        # 3. 查询同一 parent_message_id 下的所有版本，获取最大版本号
        from sqlalchemy import select, func
        max_version_result = self.db.scalars(
            select(func.max(Message.version))
            .where(
                Message.conversation_id == original_msg.conversation_id,
                Message.parent_message_id == parent_msg_id,
                Message.role == "assistant",
                Message.is_deleted.is_not(True),
            )
        ).first()
        max_version = max_version_result or 0
        new_version = max_version + 1

        # 4. 将同一 parent_message_id 下所有版本标记为非当前
        self.db.query(Message).filter(
            Message.conversation_id == original_msg.conversation_id,
            Message.parent_message_id == parent_msg_id,
            Message.role == "assistant",
        ).update({"is_current": False})
        self.db.commit()

        # 5. 提取父消息中的文件信息
        files = None
        if parent_msg and parent_msg.meta_data:
            meta_files = parent_msg.meta_data.get("files", [])
            if meta_files:
                files = []
                for f in meta_files:
                    try:
                        file_input = deserialize_file_reference(f)
                        files.append(file_input)
                    except Exception as e:
                        logger.warning(f"转换文件信息失败: {e}")

        # 6. 加载上下文（到父消息为止）
        conversation_id = original_msg.conversation_id
        filtered_history = await self._load_history_before_message(
            conversation_id=conversation_id,
            before_time=parent_msg.created_at,
            max_history=settings.AGENT_MAX_HISTORY
        )

        # 7. 调用 agent_chat（传入版本参数，由 agent_chat 保存）
        result = await self.agent_chat(
            message=user_message_content,
            conversation_id=conversation_id,
            config=config,
            files=files,
            user_id=user_id,
            variables=variables,
            web_search=web_search,
            memory=memory,
            storage_type=storage_type,
            user_rag_memory_id=user_rag_memory_id,
            workspace_id=str(workspace_id),
            history=filtered_history,
            skip_save=True,
            parent_message_id=parent_msg_id,
            version=new_version,
        )

        logger.info(
            "重新生成回复成功",
            extra={
                "original_message_id": str(message_id),
                "new_message_id": result["message_id"],
                "version": new_version,
            }
        )

        return {
            "message_id": result["message_id"],
            "message": result["message"],
            "reasoning_content": result.get("reasoning_content"),
            "version": new_version,
            "conversation_id": str(conversation_id),
            "suggested_questions": result.get("suggested_questions", []),
            "citations": result.get("citations", []),
            "audio_url": result.get("audio_url"),
            "audio_status": result.get("audio_status"),
        }

    async def regenerate_stream(
            self,
            message_id: uuid.UUID,
            config,
            workspace_id: uuid.UUID,
            user_id: str,
            variables: Optional[Dict[str, Any]] = None,
            web_search: bool = False,
            memory: bool = True,
            storage_type: Optional[str] = None,
            user_rag_memory_id: Optional[str] = None,
    ) -> AsyncGenerator[str, None]:
        """重新生成回复（流式输出，多版本支持）

        Args:
            message_id: 原 AI 回复的消息ID
            config: AgentConfig
            workspace_id: 工作空间ID
            user_id: 用户ID
            variables: 变量参数
            web_search: 是否启用网络搜索
            memory: 是否启用长期记忆
            storage_type: 存储类型
            user_rag_memory_id: RAG 记忆ID

        Yields:
            str: SSE 格式的事件数据
        """
        from app.models import Message, Conversation
        from app.core.error_codes import BizCode
        from app.core.exceptions import BusinessException
        from app.schemas.app_schema import TransferMethod

        # 1. 获取原消息
        original_msg = self.db.get(Message, message_id)
        if not original_msg or original_msg.role != "assistant":
            raise BusinessException("只能重新生成 AI 回复", BizCode.BAD_REQUEST)
        if original_msg.is_deleted:
            raise BusinessException("消息已被删除", BizCode.BAD_REQUEST)

        # 2. 获取父用户消息（找不到已回填的 parent_message_id 时按 created_at 回溯；
        # 若定位到的父消息已被逻辑删除则自动恢复，见 _locate_or_restore_parent_user_message）
        parent_msg = self._locate_or_restore_parent_user_message(original_msg)
        parent_msg_id = parent_msg.id

        user_message_content = parent_msg.content if parent_msg else ""

        # 3. 查询同一 parent_message_id 下的所有版本，获取最大版本号
        from sqlalchemy import select, func
        max_version_result = self.db.scalars(
            select(func.max(Message.version))
            .where(
                Message.conversation_id == original_msg.conversation_id,
                Message.parent_message_id == parent_msg_id,
                Message.role == "assistant",
                Message.is_deleted.is_not(True),
            )
        ).first()
        max_version = max_version_result or 0
        new_version = max_version + 1

        # 4. 将同一 parent_message_id 下所有版本标记为非当前
        self.db.query(Message).filter(
            Message.conversation_id == original_msg.conversation_id,
            Message.parent_message_id == parent_msg_id,
            Message.role == "assistant",
        ).update({"is_current": False})
        self.db.commit()

        # 5. 提取父消息中的文件信息
        files = None
        if parent_msg and parent_msg.meta_data:
            meta_files = parent_msg.meta_data.get("files", [])
            if meta_files:
                files = []
                for f in meta_files:
                    try:
                        file_input = deserialize_file_reference(f)
                        files.append(file_input)
                    except Exception as e:
                        logger.warning(f"转换文件信息失败: {e}")

        # 6. 加载上下文
        conversation_id = original_msg.conversation_id
        filtered_history = await self._load_history_before_message(
            conversation_id=conversation_id,
            before_time=parent_msg.created_at,
            max_history=settings.AGENT_MAX_HISTORY
        )

        # 7. 流式调用（传入版本参数，由 agent_chat_stream 保存）
        async for event_str in self.agent_chat_stream(
                message=user_message_content,
                conversation_id=conversation_id,
                config=config,
                files=files,
                user_id=user_id,
                variables=variables,
                web_search=web_search,
                memory=memory,
                storage_type=storage_type,
                user_rag_memory_id=user_rag_memory_id,
                workspace_id=str(workspace_id),
                history=filtered_history,
                skip_save=True,
                parent_message_id=parent_msg_id,
                version=new_version,
        ):
            yield event_str

        logger.info(
            "重新生成回复成功（流式）",
            extra={
                "original_message_id": str(message_id),
                "version": new_version,
            }
        )

    async def _load_history_before_message(
            self,
            conversation_id: uuid.UUID,
            before_time,
            max_history: int = 10
    ) -> List[Dict[str, Any]]:
        """加载指定时间之前的历史消息（用于重新生成场景）"""
        from sqlalchemy import select
        from app.models import Message

        history_msgs = self.db.scalars(
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                Message.is_current.is_not(False),
                Message.created_at < before_time,
                Message.is_deleted.is_not(True),
            )
            .order_by(Message.created_at.asc())
            .limit(max_history)
        ).all()

        filtered_history = []
        for msg in history_msgs:
            msg_dict = {
                "role": msg.role,
                "content": [{"type": "text", "text": msg.content}]
            }
            if msg.role == "user" and msg.meta_data:
                history_files = msg.meta_data.get("history_files", {})
                if history_files and history_files.get("content"):
                    msg_dict["content"].extend(history_files.get("content"))
            filtered_history.append(msg_dict)

        logger.debug(
            "加载指定时间前的历史消息",
            extra={"conversation_id": str(conversation_id), "loaded_count": len(filtered_history)}
        )

        return filtered_history


# ==================== 依赖注入函数 ====================

def get_app_chat_service(
        db: Annotated[Session, Depends(get_db)]
) -> AppChatService:
    """获取工作流服务（依赖注入）"""
    return AppChatService(db)
