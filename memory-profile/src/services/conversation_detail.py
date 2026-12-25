"""Return stable details locally; otherwise await the actual jobs result."""

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from pydantic import ValidationError
from task_bridge import BridgeError, TaskTimeoutError
from task_bridge.mem_router import TaskName

from src.common.errors import BizCode, ProfileError
from src.common.redis_cache import redis_cache
from src.middleware.auth import MemoryPrincipal
from src.repositories.conversation_detail import ConversationDetailRepository
from src.schemas.working_memory import ConversationDetailData
from src.services.end_user import EndUserService
from src.services.operations import WAIT_SECONDS
from src.services.working_memory import resolve_working_memory_user

logger = logging.getLogger(__name__)
DETAIL_CACHE_TTL_SECONDS = 300
DETAIL_CACHE_PREFIX = "working_memory_conversation_detail"
_ERROR_CODES = {
    "invalid_conversation": BizCode.INVALID_CONVERSATION,
    "model_not_found": BizCode.MODEL_NOT_FOUND,
    "llm_error": BizCode.LLM_ERROR,
    "source_changed": BizCode.SERVICE_UNAVAILABLE,
}


class ConversationDetailService:
    def __init__(self, runtime) -> None:
        self.repo = ConversationDetailRepository(runtime.postgres)
        self.users = EndUserService.from_postgres(runtime.postgres)
        self.bridge = runtime.task_bridge

    async def detail(
        self, context: MemoryPrincipal, end_user_id: str, conversation_id: str
    ) -> ConversationDetailData:
        uid = await resolve_working_memory_user(context, end_user_id, self.users)
        try:
            cid = UUID(conversation_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ProfileError(BizCode.INVALID_PARAMETER, "无效会话 ID") from exc
        row = await self.repo.read(context.workspace_id, context.tenant_id, uid, cid)
        if row is None:
            raise ProfileError(BizCode.INVALID_CONVERSATION, "Conversation not found")
        updated = row["updated_at"]
        if updated is not None:
            updated = updated.replace(tzinfo=UTC) if updated.tzinfo is None else updated
        # An existing detail is usable even when the legacy conversation row has
        # no updated_at; do not send that state through the generation cache.
        if row["detail_id"] is not None and (
            updated is None or datetime.now(UTC) - updated > timedelta(days=1)
        ):
            return ConversationDetailData.model_validate({
                **row, "question": row["question"] or [], "summary": row["summary"] or "",
                "theme": row["theme"] or "", "takeaways": row["takeaways"] or [],
                "info_score": row["info_score"] or 0,
            })
        return await self._generate_detail(
            workspace_id=context.workspace_id,
            tenant_id=context.tenant_id,
            actor_id=context.actor_id,
            end_user_id=uid,
            conversation_id=cid,
            # The cursor tracks writes; the timestamp covers conversation updates
            # that do not advance it. Neither is sent to the generation job.
            source_version=(row["write_cursor"], updated.isoformat() if updated else None),
        )

    @redis_cache(
        ttl=DETAIL_CACHE_TTL_SECONDS,
        prefix=DETAIL_CACHE_PREFIX,
        skip_args=["self", "actor_id"],
        id_arg="conversation_id",
        return_type=ConversationDetailData,
    )
    async def _generate_detail(
        self,
        workspace_id: UUID,
        tenant_id: UUID,
        actor_id: UUID,
        end_user_id: UUID,
        conversation_id: UUID,
        # Cache identity only, not part of the jobs payload.
        source_version: tuple[int, str | None],
    ) -> ConversationDetailData:
        payload = {
            "workspace_id": str(workspace_id),
            "tenant_id": str(tenant_id),
            "actor_id": str(actor_id),
            "end_user_id": str(end_user_id),
            "conversation_id": str(conversation_id),
            # The existing controller never passes request language to the service.
            "language": "zh",
        }
        try:
            task_id = await self.bridge.submit(
                TaskName.WORKING_MEMORY_DETAIL_GENERATE, kwargs=payload
            )
            status = await self.bridge.await_result(task_id, wait_seconds=WAIT_SECONDS)
        except TaskTimeoutError as exc:
            raise ProfileError(
                BizCode.SERVICE_UNAVAILABLE, "任务仍在执行，等待结果超时；请勿立即重复触发"
            ) from exc
        except BridgeError as exc:
            logger.exception("conversation detail bridge failed")
            raise ProfileError(BizCode.SERVICE_UNAVAILABLE, "任务服务暂不可用") from exc
        if not status.successful:
            raise ProfileError(BizCode.INTERNAL_ERROR, "任务执行失败，请查看任务日志")
        result = status.result
        if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
            raise ProfileError(BizCode.INTERNAL_ERROR, "任务结果格式无效")
        data = result["data"]
        if isinstance(data.get("error"), dict):
            error = data["error"]
            raise ProfileError(
                _ERROR_CODES.get(error.get("kind"), BizCode.INTERNAL_ERROR),
                str(error.get("message") or "任务执行失败"),
            )
        try:
            return ConversationDetailData.model_validate(data)
        except ValidationError as exc:
            raise ProfileError(BizCode.INTERNAL_ERROR, "任务结果格式无效") from exc
