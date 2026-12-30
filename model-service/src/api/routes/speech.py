"""仅受信应用服务和旧宿主可请求平台合成。"""

import secrets
from collections.abc import AsyncIterator
from contextlib import aclosing
from uuid import UUID

from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.types import Send

from ...errors import BizCode
from ...services.channel_cooldown import CooldownTracker
from ...services.invoke_attribution import attribution_from_headers
from ...services.invoke_service import InvokeFailure
from ..dependencies import SOURCE_HEADER, TENANT_ID_HEADER, WORKSPACE_ID_HEADER
from .invoke import Caller, DbSession, _failure_response

router = APIRouter(tags=["Invoke"])


class SpeechRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config_id: UUID
    channel_id: UUID
    model_name: str = Field(min_length=1)
    text: str = Field(min_length=1, max_length=4096, pattern=r"\S")
    voice: str = Field(min_length=1, max_length=128, pattern=r"\S")


@router.post("/speech", response_model=None)
async def speech(
    request: Request, body: SpeechRequest, db: DbSession, principal: Caller
) -> Response:
    from ...services.platform_inference import PlatformCall

    runtime = request.app.state.runtime
    token = runtime.settings.model_speech_internal_token.get_secret_value()
    tokens = request.headers.getlist("X-Internal-Token")
    if (
        not token.strip()
        or len(tokens) != 1
        or not secrets.compare_digest(token.encode(), tokens[0].encode())
        or principal.actor_id is not None
        or any(
            len(request.headers.getlist(name)) > 1
            for name in (TENANT_ID_HEADER, WORKSPACE_ID_HEADER, SOURCE_HEADER)
        )
        or principal.source not in {"application-service", "legacy-api"}
    ):
        return _failure_response(
            request, InvokeFailure(code=BizCode.FORBIDDEN, message="未授权语音调用")
        )
    platform = runtime.model_runtime.platform
    try:
        attribution = attribution_from_headers(
            request.headers,
            source=principal.source,
            workspace_id=principal.workspace_id,
            trace_id=getattr(request.state, "trace_id", None),
        )
        call = PlatformCall(
            db,
            principal.tenant_id,
            body.config_id,
            attribution,
            CooldownTracker(sessionmaker=None, enabled=False, seconds=0),
            None,
            None,
        )
        audio = platform.speech(call, body.channel_id, body.model_name, body.text, body.voice)
        # 首块之前仍能返回鉴权、准入或上游错误，不能让文件服务保存错误信封。
        first = await anext(audio)
    except InvokeFailure as failure:
        return _failure_response(request, failure)

    async def chunks() -> AsyncIterator[bytes]:
        yield first
        try:
            async for chunk in audio:
                yield chunk
        except InvokeFailure:
            # 已经开始传输，必须中断响应。上游异常链可能含鉴权头，不能进入 ASGI 日志。
            raise InvokeFailure(code=BizCode.SERVICE_UNAVAILABLE, message="平台语音中断") from None

    class AudioResponse(StreamingResponse):
        async def stream_response(self, send: Send) -> None:
            # 即使下游在响应头发出时断开，也要关闭已读首块的上游。
            async with aclosing(audio):
                await super().stream_response(send)

    return AudioResponse(chunks(), media_type="audio/mpeg")
