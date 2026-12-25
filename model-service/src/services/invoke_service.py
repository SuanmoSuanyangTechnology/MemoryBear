"""运行面 invoke 门面（M8 §2.2–§2.6）：解析 → 租户交叉校验 → 选路/解密/调用 → 归因。

调用序（一次 invoke 的完整代价）：
1. 可见性预载 ``get_by_id_async(tenant_id=...)``（本租户 ∪ is_public）：不可见与不存在同归
   404，不泄露存在性（§2.8）。租户边界在服务侧强制，不依赖调用方自律。
2. 解析 + 换渠道计划：``resolve_config_plan_async(config_row=...)`` 复用第 1 步的 ORM 行，
   查询次数与单次解析一致；组合 config 走 ``resolve_composite_plan_async`` 成员编排。
3. 编排 ``run_candidate_fallback_async``（§2.5 责任边界）：同候选瞬时重试 ≤2、仅换渠道前
   换候选、terminal/不可分类原样透传、空链/耗尽抛包内错误。
4. 归因 ``UsageEvent``：config_id 恒为入口 config（组合链成员同样归到入口）；
   provider/model_name/channel_id 取实际尝试/命中候选（成功与失败同口径）；终态经
   ``usage_publisher`` 旁路发射进部署域用量流 ``model:usage:<DB_NAME>``
   （§2.6：发射失败仅计数告警，不影响调用）。

凭据边界：明文只经 ``SecretStr`` 在包内解密点与 runtime 构造器之间流转；本模块不入日志、
不进返回值、不进 usage（失败 usage 的 error_type 只取异常类名，不取 message）。

失败一律 ``InvokeFailure``（BizCode + attempts + channel_id + 失败 usage）：可见性/入参类
失败未发起调用（usage_event=None，不发 usage 帧）；已发起调用的失败带 usage_event
（attempts 至少计 1 次请求，供告警面统计）。

llm 族（G2 非流式 / G3 流式 + 工具）：逐请求参数并进 ``provider_params`` 后重跑能力仲裁，
与配置期解析同源；``tools`` / ``tool_choice`` 走 ``bind_tools``（不进 provider_params——
provider 构造器对未知字段静默忽略，绑错通道即工具静默失效）；token 归因取自返回消息的
``usage_metadata``（流式取最后一个带 usage 的块；缺则记 0，不臆造）。

embedding / rerank 双模式：文本模式与结构化模式按模型能力选路。结构化 embedding 中，
qwen3-vl 和火山方舟可融合多个内容块，Bedrock Nova 每次接收一个内容块。

流式（G3）：``chunk_sink`` 非空 = 增量下发，runtime 的块经 ``_drain_stream`` 归一后推入
有界队列（``await put`` 背压）；首块由候选循环内 eager 拉取（``open_astream``），故首块前
失败照常同候选重试 / 换渠道，首块产出后交棒（§2.5：不再换渠道）。首帧前总档由
``invoke()`` 的 ``first_frame_timeout_s`` 施加（不含首帧后的排流），块间空闲档由
``idle_timeout_s`` 逐块计时。超时 → 504（SERVICE_UNAVAILABLE）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from error_core.supplier import ChannelFailure, ProviderFailure
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from observability_core.trace import get_trace_id
from redbear_model import (
    AudioTaskStatus,
    AudioTranscriptionRequest,
    AudioTranscriptionResult,
    ChannelSwitchExhaustedError,
    CredentialDecryptError,
    EmbeddingPurpose,
    EmbeddingRequest,
    ImageEmbeddingContent,
    InvalidProviderResponseError,
    ModelConfigDeprecatedError,
    ModelConfigInactiveError,
    ModelProfile,
    ModelProvider,
    ModelTaskFailedError,
    ModelType,
    NoAvailableChannelError,
    RerankCandidateView,
    ResolvedModelConfig,
    SpeedbearChannelMissingError,
    TextEmbeddingContent,
    UnsupportedModelProviderError,
    UsageEvent,
    UsageStatus,
    is_qwen3_vl_embedding,
    is_qwen3_vl_reranker,
    open_astream,
    publish_usage_safely,
    run_candidate_fallback_async,
    upstream_error_code,
)
from redbear_model.orchestration import FailoverCandidate, FallbackOutcome
from redbear_model.providers.bedrock import is_bedrock_nova_embedding
from redbear_model.runtime import (
    RedBearAudioTranscriber,
    RedBearEmbeddings,
    RedBearImageGenerator,
    RedBearLLM,
    RedBearRerank,
    RedBearVideoGenerator,
    messages_from_wire,
    normalize_runtime_flags,
)
from redbear_model.runtime.client_pool import ModelClientPool
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..config import current_settings
from ..errors import BizCode, http_status_for
from ..infrastructure.model_provider_config import get_default_provider_api_base
from ..repositories.model_repository import ModelConfigRepository
from ..schemas.invoke_schema import (
    ASRInvokeRequest,
    EmbeddingInvokeRequest,
    EmbeddingParams,
    ImageContentBlock,
    ImageInvokeRequest,
    ImageParams,
    InvokeRequestBody,
    LLMInvokeRequest,
    LLMParams,
    MediaRef,
    MediaUrlRef,
    RerankInvokeRequest,
    RerankParams,
    TextContentBlock,
    VideoInvokeRequest,
    VideoParams,
)
from ..sensitive import SensitiveDataFilter
from .channel_cooldown import CooldownTracker, build_availability_hook
from .channel_registry import (
    LLM_MERGE_KEYS,
    SOURCE,
    PlatformMember,
    confirm_embedding_space,
    platform_candidates,
    platform_model_id,
    record_custom_index,
    resolve_composite_plan_async,
    resolve_config_plan_async,
)
from .channel_service import cipher_from_env
from .embedding_space import compatible, evidence, has_prior_use
from .invoke_diagnostics import current_diagnostics
from .usage_publisher import usage_publisher

if TYPE_CHECKING:
    from .platform_inference import PlatformCall, PlatformInference

logger = logging.getLogger(__name__)

# §2.8：不可见/不存在一律 404（本门面给定 HTTP 语义，端点不二次解释）
_NOT_FOUND_STATUS = 404


class InvokeFailure(Exception):
    """invoke 终态失败：码面 + 归因，供端点渲染信封或 SSE ``error`` 帧。

    ``msg`` 是本地化用户文案（可缺省，渲染期回落到消息目录），``message``/``detail``
    是诊断串；``retryable`` 缺省按 HTTP ≥ 500 派生，供应商映射可显式覆盖。
    """

    def __init__(
        self,
        *,
        code: int | str | BizCode,
        message: str,
        msg: str | None = None,
        detail: str | None = None,
        http_status: int | None = None,
        attempts: int = 0,
        channel_id: uuid.UUID | None = None,
        retryable: bool | None = None,
        retry_after_seconds: int | None = None,
        usage_event: UsageEvent | None = None,
        silent: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.msg = msg
        self.detail = detail if detail is not None else message
        self.http_status = http_status_for(code) if http_status is None else http_status
        self.retryable = self.http_status >= 500 if retryable is None else retryable
        self.attempts = attempts
        self.channel_id = channel_id
        self.retry_after_seconds = retry_after_seconds
        self.usage_event = usage_event
        self.silent = silent


@dataclass(frozen=True)
class InvokeAttribution:
    """请求头归因（设计 §2.6：头通道而非 body 字段）。"""

    source_service: str
    request_id: str | None = None
    resource_type: str | None = None
    resource_id: uuid.UUID | None = None
    workspace_id: uuid.UUID | None = None
    invocation_id: uuid.UUID | None = None


@dataclass(frozen=True)
class InvokeOutcome:
    data: dict[str, Any]
    usage_event: UsageEvent
    status: UsageStatus


# ---------------- 分族调用 ----------------


def _embedding_data(vectors: list) -> dict[str, Any]:
    return {
        "vectors": vectors,
        "usage": {"count": len(vectors), "dimension": len(vectors[0])},
    }


async def _invoke_embedding(
    resolved: ResolvedModelConfig,
    params: EmbeddingParams,
    *,
    platform_batch: bool = False,
    client_pool: ModelClientPool | None = None,
) -> dict[str, Any]:
    """文本批量向量化，每条独立输入对应一个向量。

    ``client_pool`` 由调用方注入进程级池（连接复用 + 并发闸门）；缺省自建（aclose 按
    所有权判定，借用池不会被本实例关闭）。rerank 族包内 runtime 不支持池注入。
    """
    runtime = RedBearEmbeddings(resolved, client_pool=client_pool)
    try:
        texts = list(params.input)
        tokens = 0
        if platform_batch:
            vectors, tokens = await runtime.aembed_text_batch(texts)
        elif resolved.protocol:
            vectors = await runtime.aembed_documents(texts)
        else:
            vectors = await asyncio.to_thread(runtime.embed_documents, texts)
        if len(vectors) != len(texts):
            raise InvalidProviderResponseError("embedding", "vector count does not match input")
        dimension = len(vectors[0]) if vectors else 0
        if not dimension or any(len(vector) != dimension for vector in vectors):
            raise InvalidProviderResponseError("embedding", "empty or inconsistent vectors")
    finally:
        await runtime.aclose()
    data = _embedding_data([list(vector) for vector in vectors])
    if platform_batch:
        data["usage_metadata"] = {"input_tokens": tokens}
    return data


async def _invoke_embedding_structured(
    resolved: ResolvedModelConfig,
    params: EmbeddingParams,
    *,
    client_pool: ModelClientPool | None = None,
) -> dict[str, Any]:
    """结构化 embedding（G4b：contents + purpose）：按模型能力选路，响应恒为单向量。

    - qwen3-vl（``is_qwen3_vl_embedding``）：包内 ``EmbeddingRequest`` 单向量融合
      （2048 维），usage（含 image_tokens）原样透传。
    - volcano：``embed_multimodal`` 多模态宽入（OpenAI 内容块形状），批内容整体融合。
    - Bedrock Nova：单个文本或图片内容块。
    """
    if params.purpose is None or params.contents is None:
        # schema 互斥校验已保证；非 HTTP 构造路径（内部/测试）违反即契约违规
        raise InvokeFailure(
            code=BizCode.INVALID_PARAMETER,
            message="结构化 embedding 需要 purpose 与 contents",
        )
    is_qwen = is_qwen3_vl_embedding(resolved)
    is_nova = is_bedrock_nova_embedding(resolved)
    if not (is_qwen or is_nova or resolved.provider is ModelProvider.VOLCANO):
        raise InvokeFailure(
            code=BizCode.INVALID_PARAMETER,
            message=(
                f"模型 {resolved.model_name} 不支持结构化 embedding 入参"
                "（支持 qwen3-vl embedding、火山方舟和 Bedrock Nova）"
            ),
        )
    if is_nova and (
        len(params.contents) != 1
        or (
            isinstance(params.contents[0], ImageContentBlock)
            and params.contents[0].media_type == "image/bmp"
        )
    ):
        raise InvokeFailure(
            code=BizCode.INVALID_PARAMETER,
            message="Bedrock Nova 每次需要一条文本或一张 JPEG、PNG、WebP 图片",
        )
    runtime = RedBearEmbeddings(resolved, client_pool=client_pool)
    try:
        if is_qwen:
            result = await runtime.aembed_contents(
                EmbeddingRequest(
                    purpose=EmbeddingPurpose(params.purpose),
                    contents=tuple(
                        _package_content_block(block) for block in params.contents
                    ),
                )
            )
            return {
                "vector": list(result.vector),
                "dimension": result.dimension,
                "usage": dict(result.usage),
            }
        if is_nova:
            vector = await asyncio.to_thread(
                runtime.embed_nova,
                _package_content_block(params.contents[0]),
                EmbeddingPurpose(params.purpose),
            )
        else:
            vectors = await runtime.aembed_multimodal(
                [_volcano_content_block(block) for block in params.contents]
            )
            if len(vectors) != 1 or not vectors[0]:
                raise InvalidProviderResponseError("embedding", "expected one non-empty Ark vector")
            vector = list(vectors[0])
        return {"vector": vector, "dimension": len(vector), "usage": {}}
    finally:
        await runtime.aclose()


def _package_content_block(
    block: TextContentBlock | ImageContentBlock,
) -> TextEmbeddingContent | ImageEmbeddingContent:
    """wire 内容块 → 包 contract（字段镜像，仅类型转换）。"""
    if isinstance(block, TextContentBlock):
        return TextEmbeddingContent(text=block.text)
    return ImageEmbeddingContent(
        media_type=block.media_type,
        data_uri=block.data_uri,
        decoded_bytes=block.decoded_bytes,
    )


def _volcano_content_block(block: TextContentBlock | ImageContentBlock) -> dict[str, Any]:
    """wire 内容块 → volcano 多模态宽入（OpenAI 内容块形状）。"""
    if isinstance(block, TextContentBlock):
        return {"type": "text", "text": block.text}
    return {"type": "image_url", "image_url": {"url": block.data_uri}}


async def _invoke_rerank(resolved: ResolvedModelConfig, params: RerankParams) -> dict[str, Any]:
    """rerank 族文本模式：包内 RedBearRerank（provider 适配与 qwen3-vl 分支在包内）。"""
    runtime = RedBearRerank(resolved)
    try:
        results = await asyncio.to_thread(
            runtime.rerank,
            list(params.documents),
            params.query,
            top_n=-1 if params.top_n is None else params.top_n,
        )
    finally:
        await runtime.aclose()
    return {
        "results": [
            {"index": item["index"], "relevance_score": item["relevance_score"]}
            for item in results
        ]
    }


async def _invoke_rerank_multimodal(
    resolved: ResolvedModelConfig,
    params: RerankParams,
) -> dict[str, Any]:
    """rerank 族多模态模式（G4b：query_content + views）：qwen3-vl rerank 原生多模态。

    响应形状与文本路径一致（``{"results": [{"index", "relevance_score"}]}``）；
    适配器返回数组位置下标，此处映射回 ``views[].chunk_index``（调用方候选序号，
    结果按此回指）。``top_n`` 缺省 = 视图数（schema 已限 ≤ len(views)，包内适配器同口径）。
    """
    if params.query_content is None or params.views is None:
        # schema 互斥校验已保证；非 HTTP 构造路径（内部/测试）违反即契约违规
        raise InvokeFailure(
            code=BizCode.INVALID_PARAMETER,
            message="多模态 rerank 需要 query_content 与 views",
        )
    if not is_qwen3_vl_reranker(resolved):
        raise InvokeFailure(
            code=BizCode.INVALID_PARAMETER,
            message=f"模型 {resolved.model_name} 不支持多模态 rerank（views 入参）",
        )
    views = tuple(
        RerankCandidateView(
            chunk_index=view.chunk_index,
            kind=view.kind,
            content=view.content,
            image_index=view.image_index,
        )
        for view in params.views
    )
    runtime = RedBearRerank(resolved)
    try:
        scores = await runtime.arerank_multimodal(
            _package_content_block(params.query_content),
            views,
            top_n=params.top_n if params.top_n is not None else len(views),
        )
    finally:
        await runtime.aclose()
    return {
        "results": [
            {
                "index": views[score.input_index].chunk_index,
                "relevance_score": score.relevance_score,
            }
            for score in scores
        ]
    }


# ---------------- 媒体族（G4a：asr / image / video） ----------------

#: 媒体任务式轮询缺省（settings 缺省来自 config.py；此处服务直调/测试场景）
_MEDIA_POLL_INTERVAL_S = 1.0
_MEDIA_POLL_TIMEOUT_S = 600.0


def _media_source(ref: MediaRef) -> str:
    """MediaRef → 上游可吃形态（§2.3 双通道）：url 直传；inline 转 data URI。

    inline 的落地能力按上游定：Ark 图文/视频生成接受 ``data:{mime};base64,...``；
    DashScope 文件转写只接受公网 http(s) URL——asr 分支在 ``_family_invoker``
    入参期响亮拒止，不在此处静默降级。
    """
    if isinstance(ref, MediaUrlRef):
        return ref.url
    return f"data:{ref.mime};base64,{ref.data_b64}"


def _transcript_dump(result: AudioTranscriptionResult) -> dict[str, Any]:
    """``AudioTranscriptionResult`` → 可序列化结果体（宿主按 ``text`` 回填）。"""
    return {
        "text": result.text,
        "tracks": [
            {
                "channel_id": track.channel_id,
                "text": track.text,
                "sentences": [
                    {
                        "text": sentence.text,
                        "sentence_id": sentence.sentence_id,
                        "language": sentence.language,
                        "start_ms": sentence.start_ms,
                        "end_ms": sentence.end_ms,
                        "words": [
                            {
                                "text": word.text,
                                "punctuation": word.punctuation,
                                "start_ms": word.start_ms,
                                "end_ms": word.end_ms,
                            }
                            for word in sentence.words
                        ],
                    }
                    for sentence in track.sentences
                ],
            }
            for track in result.tracks
        ],
        "usage": result.usage.model_dump(),
    }


async def _invoke_asr(
    resolved: ResolvedModelConfig,
    *,
    file_url: str,
    client_pool: ModelClientPool | None = None,
    poll_interval_s: float,
    poll_timeout_s: float,
) -> dict[str, Any]:
    """asr 族：包内 RedBearAudioTranscriber 三段式（submit → 轮询 → fetch_result）。

    轮询归服务侧（宿主/km 零协议面）：invoke 阻塞至任务完成或 ``poll_timeout_s`` 超时；
    FAILED/UNKNOWN 状态退出轮询，由 ``afetch_result``（包内 ``_ready``）响亮抛错。
    """
    runtime = RedBearAudioTranscriber(resolved, client_pool=client_pool)
    try:
        task = await runtime.asubmit(AudioTranscriptionRequest(file_url=file_url))
        deadline = time.monotonic() + poll_timeout_s
        while task.status in {AudioTaskStatus.PENDING, AudioTaskStatus.RUNNING}:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"ASR task polling timed out after {poll_timeout_s:g}s")
            await asyncio.sleep(min(poll_interval_s, remaining))
            task = await runtime.aget_task(task.ref)
        result = await runtime.afetch_result(task.ref)
    finally:
        await runtime.aclose()
    return _transcript_dump(result)


async def _invoke_image(resolved: ResolvedModelConfig, params: ImageParams) -> dict[str, Any]:
    """image 族（生成）：Ark ``images.generate`` 单次调用；参考图经双通道解析。

    ``negative_prompt`` / ``n>1`` 在上游无对应参数（Ark SDK 签名固定），入参期拒止。
    """
    runtime = RedBearImageGenerator(resolved)
    try:
        response = await runtime.agenerate(
            params.prompt,
            image=(
                None
                if params.reference_image is None
                else _media_source(params.reference_image)
            ),
            size=params.size or "2K",
        )
    finally:
        await runtime.aclose()
    return response


async def _invoke_video(
    resolved: ResolvedModelConfig,
    params: VideoParams,
    *,
    poll_interval_s: float,
    poll_timeout_s: float,
) -> dict[str, Any]:
    """video 族（生成）：Ark 任务式（create → 轮询 → succeeded 快照为结果体）。

    参考图走 content 的 ``reference_image`` 角色（url / data URI）；FAILED/CANCELLED
    抛 ``ModelTaskFailedError``（与 asr 路径同错误词汇），未知状态响亮报错。
    """
    runtime = RedBearVideoGenerator(resolved)
    try:
        created = await runtime.agenerate(
            params.prompt,
            reference_images=(
                None
                if params.reference_image is None
                else [_media_source(params.reference_image)]
            ),
            resolution=params.resolution,
        )
        task_id = created.get("id") if isinstance(created, dict) else None
        if not isinstance(task_id, str) or not task_id:
            raise InvalidProviderResponseError("video.create", "missing task id")
        deadline = time.monotonic() + poll_timeout_s
        while True:
            snapshot = await runtime.aget_task_status(task_id)
            status = snapshot.get("status") if isinstance(snapshot, dict) else None
            if status == "succeeded":
                return snapshot
            if status in {"failed", "cancelled"}:
                raise ModelTaskFailedError("video.get_task")
            if status not in {"queued", "running"}:
                raise InvalidProviderResponseError("video.get_task", "unknown task status")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"video task polling timed out after {poll_timeout_s:g}s")
            await asyncio.sleep(min(poll_interval_s, remaining))
    finally:
        await runtime.aclose()


def _with_llm_params(
    resolved: ResolvedModelConfig,
    params: LLMParams,
    *,
    streaming: bool = False,
) -> ResolvedModelConfig:
    """逐请求参数并进 ``provider_params``，并按能力事实重跑仲裁。

    与配置期解析（resolver ``_runtime_flags`` + ``normalize_runtime_flags``）同源：能力
    不允许的开关被降级并告警，而不是把矛盾参数交给 provider。

    ``streaming=True``（流式请求）把 ``streaming`` 提示并进 provider_params：openai 兼容族
    借它开 ``stream_usage``（末帧带 usage，token 归因不丢），三族 provider 都把它当
    config-only（不进构造器）。
    """
    merged = dict(resolved.provider_params)
    for key in LLM_MERGE_KEYS:
        value = getattr(params, key)
        if value is not None:
            merged[key] = value
    if streaming:
        merged["streaming"] = True
    raw_budget = merged.get("thinking_budget_tokens")
    deep_thinking, thinking_budget, json_output = normalize_runtime_flags(
        resolved.profile.features,
        bool(merged.get("deep_thinking", False)),
        int(raw_budget) if raw_budget is not None else None,
        bool(merged.get("json_output", False)),
        resolved.model_name,
    )
    return resolved.model_copy(
        update={
            "provider_params": merged,
            "deep_thinking": deep_thinking,
            "thinking_budget_tokens": thinking_budget,
            "json_output": json_output,
        }
    )


def _materialize_default_base(resolved: ResolvedModelConfig) -> ResolvedModelConfig:
    """渠道 api_base 空（provider 级渠道恒 NULL）→ 按能力物化 provider 公共基地址。

    与 ``ModelApiKeyService._runtime_api_key_from_resolved`` 同语义（本地 provider
    无默认地址，保持空并由下游明确报错）。invoke 直喂包 runtime、不经旧壳：不物化时
    speedbear 会落到 OpenAI SDK 默认端点（api.openai.com）而 401（2026-10-08 回归：
    公共 speedbear 模型经平台渠道 invoke 全挂）。
    """
    if resolved.base_url:
        return resolved
    default = get_default_provider_api_base(resolved.provider, resolved.profile.type)
    if not default:
        return resolved
    return resolved.model_copy(update={"base_url": default})


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _token_counts(message: Any) -> dict[str, int] | None:
    """``usage_metadata`` 优先，兜底 ``response_metadata.token_usage``（OpenAI 原生字段）。

    两者皆缺（供应商不回 usage）→ ``None``：宿主按「无 token 事实」处理，不臆造 0。
    """
    usage = getattr(message, "usage_metadata", None)
    if isinstance(usage, Mapping) and (
        usage.get("input_tokens") is not None or usage.get("output_tokens") is not None
    ):
        input_tokens = _as_int(usage.get("input_tokens"))
        output_tokens = _as_int(usage.get("output_tokens"))
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": _as_int(usage.get("total_tokens")) or (input_tokens + output_tokens),
        }
    metadata = getattr(message, "response_metadata", None)
    token_usage = (
        metadata.get("token_usage") if isinstance(metadata, Mapping) else None
    )
    if isinstance(token_usage, Mapping):
        input_tokens = _as_int(token_usage.get("prompt_tokens"))
        output_tokens = _as_int(token_usage.get("completion_tokens"))
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": _as_int(token_usage.get("total_tokens"))
            or (input_tokens + output_tokens),
        }
    return None


def _result_tokens(data: Mapping[str, Any]) -> tuple[int, int]:
    """结果体里的 token 归因（``usage_metadata`` 缺失 → (0, 0)，仅非 llm 族会发生）。"""
    usage = data.get("usage_metadata")
    if not isinstance(usage, Mapping):
        return 0, 0
    return _as_int(usage.get("input_tokens")), _as_int(usage.get("output_tokens"))


def _tool_calls_dump(message: Any) -> list[dict[str, Any]]:
    """``AIMessage.tool_calls`` → wire 形状（与 ``_serialize_message`` 同口径）。

    工具绑定后 provider 在消息里回 tool_calls；流式下的增量片段由宿主按 chunk 自行拼装。
    """
    calls = getattr(message, "tool_calls", None) or []
    return [
        {"name": call.get("name"), "args": call.get("args") or {}, "id": call.get("id")}
        for call in calls
        if isinstance(call, Mapping)
    ]


class InvokeTimeout(TimeoutError):
    """门面内部超时身份：与供应商超时（同为 TimeoutError）区分，精确映射 504。"""


def _bound_runtime(runtime: Any, params: LLMParams) -> Any:
    """``tools`` / ``tool_choice`` 经 ``bind_tools`` 施加（不进 provider_params）。

    落进 provider_params 会被 provider 构造器静默吞掉（ChatOpenAI ``extra='ignore'``），
    工具静默失效比报错更坏；底层 runtime 无 ``bind_tools``（如 OllamaLLM）时响亮拒止。
    """
    if not params.tools:
        return runtime
    diagnostics = current_diagnostics()
    if diagnostics is not None:
        diagnostics.stage = "tool_prepare"
    bind = getattr(runtime, "bind_tools", None)
    if not callable(bind):
        raise InvokeFailure(
            code=BizCode.INVALID_PARAMETER,
            message="当前模型运行时不支持工具调用（底层 runtime 无 bind_tools）",
        )
    bound = bind(params.tools, tool_choice=params.tool_choice)
    if diagnostics is not None:
        diagnostics.stage = "provider_call"
    return bound


def _chunk_payload(chunk: Any) -> dict[str, Any]:
    """流式块 → wire 形状（``AIMessageChunk.model_dump(mode="json")``）。

    ChatOpenAI/ChatBedrock 的 ``astream`` 出 ``AIMessageChunk``；``BaseLLM``（OllamaLLM）
    出 ``GenerationChunk``（``.message`` 即 AIMessageChunk）。两者之外属实现变更，
    响亮报错好过静默丢块。
    """
    if isinstance(chunk, AIMessageChunk):
        return chunk.model_dump(mode="json")
    message = getattr(chunk, "message", None)
    if isinstance(message, AIMessageChunk):
        return message.model_dump(mode="json")
    text = getattr(chunk, "text", None)
    if isinstance(text, str):
        return AIMessageChunk(content=text).model_dump(mode="json")
    raise TypeError(f"unsupported stream chunk type: {type(chunk).__name__}")


async def _drain_stream(
    stream: AsyncIterator[Any],
    sink: asyncio.Queue[dict[str, Any]],
    *,
    idle_timeout_s: float | None,
) -> dict[str, Any]:
    """逐块归一 → ``sink.put``（有界队列背压）；返回 ``{"usage_metadata": counts}``。

    计数取最后一个带 usage 的块（openai 兼容族 ``stream_usage=True`` 末帧带 usage）；
    供应商不回 usage → counts 为 None，``_result_tokens`` 记 0，不臆造。

    ``idle_timeout_s`` 按块间计时（每块重新起算）：供应商长时间无增量 → ``InvokeTimeout``
    （宿主拿到结构化 error 帧，好过裸 idle 断连）。超时/取消路径在 ``finally`` 里
    ``aclose()`` 归还上游连接（取消态下挂起即抛，由 GC 兜底）。
    """
    counts: dict[str, int] | None = None
    try:
        while True:
            try:
                if idle_timeout_s is None:
                    chunk = await stream.__anext__()
                else:
                    chunk = await asyncio.wait_for(
                        stream.__anext__(), timeout=idle_timeout_s
                    )
            except StopAsyncIteration:
                break
            except TimeoutError as exc:
                raise InvokeTimeout(
                    f"流式响应空闲超时（>{idle_timeout_s:g}s 无增量）"
                ) from exc
            message = (
                chunk
                if isinstance(chunk, AIMessageChunk)
                else getattr(chunk, "message", chunk)
            )
            chunk_counts = _token_counts(message)
            if chunk_counts is not None:
                counts = chunk_counts
            await sink.put(_chunk_payload(chunk))
    finally:
        with contextlib.suppress(Exception):
            await stream.aclose()
    return {"usage_metadata": counts}


async def _invoke_llm(
    resolved: ResolvedModelConfig,
    params: LLMParams,
    messages: list[BaseMessage],
    *,
    client_pool: ModelClientPool | None = None,
) -> dict[str, Any]:
    """llm 族（非流式）：包内 RedBearLLM（``ainvoke`` 原生 async，首块档超时可真正取消上游）。

    返回体是 ``AIMessage`` 的可校验 dump：调用方（包内 ``RemoteRedBearChatModel``）按
    ``_result_message`` 还原；``usage_metadata`` 同时供本门面归因 token。
    """
    runtime = RedBearLLM(_with_llm_params(resolved, params), client_pool=client_pool)
    message = await _bound_runtime(runtime, params).ainvoke(messages)
    if isinstance(message, str):
        # BaseLLM 语义（如 provider=ollama 的 OllamaLLM）非流式返回裸文本，
        # 归一为文本消息后走同一 dump 口径；否则 message.content 触发 AttributeError
        message = AIMessage(content=message)
    return {
        "content": message.content,
        "tool_calls": _tool_calls_dump(message),
        "additional_kwargs": dict(getattr(message, "additional_kwargs", None) or {}),
        "response_metadata": dict(getattr(message, "response_metadata", None) or {}),
        "usage_metadata": _token_counts(message),
    }


async def _invoke_llm_stream(
    resolved: ResolvedModelConfig,
    params: LLMParams,
    messages: list[BaseMessage],
    *,
    client_pool: ModelClientPool | None = None,
) -> AsyncIterator[Any]:
    """llm 族（流式）：``open_astream`` 在候选循环内 eager 拉首块（首块前失败可换渠道）。

    返回惰性异步迭代器（首块已拉出并被链回）；排流由调用方经 ``_drain_stream`` 完成。
    ``streaming`` 提示并入 provider_params：末帧带 usage，token 归因不丢。
    """
    runtime = RedBearLLM(
        _with_llm_params(resolved, params, streaming=True), client_pool=client_pool
    )
    bound = _bound_runtime(runtime, params)
    return await open_astream(lambda: bound.astream(messages))


def _family_invoker(
    request: InvokeRequestBody,
    messages: list[BaseMessage],
    *,
    client_pool: ModelClientPool | None = None,
    media_poll_interval_s: float = _MEDIA_POLL_INTERVAL_S,
    media_poll_timeout_s: float = _MEDIA_POLL_TIMEOUT_S,
) -> Callable[[ResolvedModelConfig], Awaitable[Any]]:
    """按族取调用闭包；入参不可支持一律终态拒止（不做静默忽略）。

    全族开放（G4a 起）：llm（G2 非流式 / G3 流式 + 工具）、embedding / rerank（G1）、
    asr / image / video（G4a）。llm 流式的返回物是异步迭代器（``invoke`` 里再排流）。
    """
    if isinstance(request, LLMInvokeRequest):
        params = request.params
        if request.stream:
            return lambda resolved: _invoke_llm_stream(
                resolved, params, messages, client_pool=client_pool
            )
        return lambda resolved: _invoke_llm(
            resolved, params, messages, client_pool=client_pool
        )
    if isinstance(request, EmbeddingInvokeRequest):
        if request.params.dimensions is not None:
            raise _unsupported_param("embedding dimensions")
        params = request.params
        if params.contents is not None:
            return lambda resolved: _invoke_embedding_structured(
                resolved, params, client_pool=client_pool
            )
        return lambda resolved: _invoke_embedding(resolved, params, client_pool=client_pool)
    if isinstance(request, RerankInvokeRequest):
        if request.params.instruct is not None:
            raise _unsupported_param("rerank instruct")
        params = request.params
        if params.views is not None:
            return lambda resolved: _invoke_rerank_multimodal(resolved, params)
        return lambda resolved: _invoke_rerank(resolved, params)
    if isinstance(request, ASRInvokeRequest):
        audio = request.params.audio
        if not isinstance(audio, MediaUrlRef):
            # DashScope 文件转写只接受公网 URL，无法消费 inline bytes（无对象存储设施）
            raise InvokeFailure(
                code=BizCode.INVALID_PARAMETER,
                message=(
                    "asr 族 inline 音频暂不支持：DashScope 文件转写仅接受公网 "
                    "http(s) URL（kind=url），请先上传对象存储"
                ),
            )
        if request.params.format is not None:
            raise _unsupported_param("asr format")
        if request.params.sample_rate is not None:
            raise _unsupported_param("asr sample_rate")
        file_url = audio.url
        return lambda resolved: _invoke_asr(
            resolved,
            file_url=file_url,
            client_pool=client_pool,
            poll_interval_s=media_poll_interval_s,
            poll_timeout_s=media_poll_timeout_s,
        )
    if isinstance(request, ImageInvokeRequest):
        params = request.params
        if params.negative_prompt is not None:
            raise _unsupported_param("image negative_prompt")
        if params.n not in (None, 1):
            raise _unsupported_param("image n>1")
        return lambda resolved: _invoke_image(resolved, params)
    if isinstance(request, VideoInvokeRequest):
        params = request.params
        if params.negative_prompt is not None:
            raise _unsupported_param("video negative_prompt")
        if params.n not in (None, 1):
            raise _unsupported_param("video n>1")
        return lambda resolved: _invoke_video(
            resolved,
            params,
            poll_interval_s=media_poll_interval_s,
            poll_timeout_s=media_poll_timeout_s,
        )
    raise InvokeFailure(
        code=BizCode.INVALID_PARAMETER,
        message=(
            f"invoke 不支持 type={request.type} 的族"
            "（当前支持：llm / embedding / rerank / asr / image / video）"
        ),
    )


_CHAT_INPUTS = {
    "text": "text",
    "image_url": "image",
    "image": "image",
    "input_audio": "audio",
    "video_url": "video",
}


def _check_custom_request(profile: ModelProfile, request: InvokeRequestBody) -> None:
    """在旧适配器降级参数、补默认能力之前检查真实声明。"""
    if request.type != profile.type:
        raise InvokeFailure(code=BizCode.INVALID_PARAMETER, message="连接未开放此模型类型或能力")
    if isinstance(request, EmbeddingInvokeRequest):
        if request.params.input is None:
            raise _unsupported_param("embedding contents")
        return
    if not isinstance(request, LLMInvokeRequest):
        raise _unsupported_param(request.type)

    params = request.params
    required = set()
    if params.enable_search:
        raise _unsupported_param("enable_search")
    if params.deep_thinking or params.thinking_budget_tokens is not None:
        required.add("thinking")
    if params.json_output or params.response_format is not None:
        if params.deep_thinking:
            raise _unsupported_param("deep_thinking + json_output")
        required.add("json_output")
    if params.tools or params.tool_choice is not None:
        required.add("function_call")
    if isinstance(params.tool_choice, dict) and params.tool_choice.get("type") != "function":
        raise _unsupported_param("tool_choice")
    if any(tool.get("type") != "function" for tool in params.tools or ()):
        raise _unsupported_param("tools")
    for message in params.messages:
        if message.get("role") == "tool" or message.get("tool_calls"):
            required.add("function_call")
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                kind = block.get("type") if isinstance(block, dict) else "text"
                if isinstance(block, dict) and any(
                    key != kind and key in _CHAT_INPUTS for key in block
                ):
                    raise _unsupported_param("message content")
                if (
                    not isinstance(kind, str)
                    or _CHAT_INPUTS.get(kind) not in profile.input_modalities
                ):
                    raise _unsupported_param("message content")
    if not required.issubset(profile.features):
        raise InvokeFailure(code=BizCode.INVALID_PARAMETER, message="模型未声明请求所需的能力")


def _unsupported_param(name: str) -> InvokeFailure:
    return InvokeFailure(
        code=BizCode.INVALID_PARAMETER,
        message=f"{name} 暂不支持：该参数无供应商无关的实现，静默忽略会返回错误形态结果",
    )


# ---------------- 失败映射 ----------------


def _not_found(config_id: uuid.UUID) -> InvokeFailure:
    return InvokeFailure(
        code=BizCode.MODEL_NOT_FOUND,
        message=f"模型配置不存在或无权访问: {config_id}",
        http_status=_NOT_FOUND_STATUS,
    )


_FAILURE_CODES: tuple[tuple[type[BaseException], BizCode], ...] = (
    (ModelConfigDeprecatedError, BizCode.MODEL_DEPRECATED),
    (ModelConfigInactiveError, BizCode.CHANNEL_DISABLED),
    (SpeedbearChannelMissingError, BizCode.SPEEDBEAR_CHANNEL_MISSING),
    (UnsupportedModelProviderError, BizCode.PROVIDER_NOT_SUPPORTED),
    (ChannelSwitchExhaustedError, BizCode.NO_AVAILABLE_CHANNEL),
    (NoAvailableChannelError, BizCode.NO_AVAILABLE_CHANNEL),
    (CredentialDecryptError, BizCode.CREDENTIAL_DECRYPT_ERROR),
)


_STATUS_IN_TEXT = re.compile(r"status_code:\s*(\d{3})\b")


def _provider_status(exc: BaseException) -> int | None:
    """异常链上的供应商 HTTP 状态：对象属性优先（与包内谓词同源），文案兜底。

    dashscope 原生链路（langchain 的 DashScopeEmbeddings / DashScopeRerank）对 400/401
    抛裸 ValueError/RuntimeError，状态码只在 ``"status_code: 401 \\n code: ..."`` 文案里，
    无属性可取；宿主旧口径同样按文本标记识别认证失败（见 app/services/model_service.py
    的 _AUTH_ERROR_MARKERS）。429/5xx 走 HTTPError(response=...) 携带属性，不受此影响。
    """
    current: BaseException | None = exc
    for _ in range(8):
        if current is None:
            break
        status = getattr(current, "status_code", None)
        if status is None:
            response = getattr(current, "response", None)
            status = response.get("status_code") if isinstance(response, dict) else getattr(
                response, "status_code", None
            )
        if status is not None:
            try:
                return int(status)
            except (TypeError, ValueError):
                return None
        current = current.__cause__ or current.__context__
    match = _STATUS_IN_TEXT.search(str(exc))
    return int(match.group(1)) if match else None


def _failure_code(exc: BaseException) -> BizCode:
    for error_type, code in _FAILURE_CODES:
        if isinstance(exc, error_type):
            return code
    status = _provider_status(exc)
    if status == 429:
        return BizCode.RATE_LIMITED
    if status in (401, 403):
        return BizCode.API_KEY_INVALID
    if status == 402:
        # 402 恒为额度不足，不能落到下面的 4xx 参数错误兜底。
        return BizCode.QUOTA_EXCEEDED
    if status is not None and 400 <= status < 500:
        return BizCode.INVALID_PARAMETER
    return BizCode.INTERNAL_ERROR


def _last_channel_id(exc: BaseException) -> uuid.UUID | None:
    """聚合报错的最后一个候选渠道（§2.4 error 帧的 channel_id）。"""
    failures = getattr(exc, "failures", None)
    if not failures:
        return None
    return failures[-1].channel_id


def format_failure_detail(
    failure: ProviderFailure,
    *,
    channel_id: uuid.UUID | None,
    attempts: int,
) -> str:
    from error_core.diagnostics import format_diagnostics

    return format_diagnostics(
        provider=failure.provider,
        upstream_status=failure.http_status,
        upstream_code=failure.upstream_code,
        channel=None if channel_id is None else str(channel_id),
        attempts=attempts,
        trace_id=get_trace_id(),
        detail=failure.message,
    )


def _channel_diagnostics(
    failures: list[ChannelFailure], *, attempts: int
) -> str:
    from error_core.diagnostics import DiagnosticEntry, format_channel_diagnostics

    entries = [
        DiagnosticEntry(
            provider=failure.provider,
            upstream_status=failure.http_status,
            upstream_code=failure.upstream_code,
            channel=None if failure.channel_id is None else str(failure.channel_id),
            attempts=attempts,
            detail=failure.message,
        )
        for failure in failures
    ]
    return format_channel_diagnostics(entries, trace_id=get_trace_id())


#: 402 额度不足的分级文案（只按 error_code 选本地文案，不透传上游 message：
#: 上游声明文案可能调整，且 msg 需中英双语）。未细分与未知 error_code 走 generic。
_QUOTA_MESSAGE_KEYS: tuple[tuple[str, str], ...] = (
    ("BILLING_TENANT_", "errors.invoke.quota_tenant"),
    ("BILLING_PROJECT_", "errors.invoke.quota_project"),
    ("BILLING_API_KEY_", "errors.invoke.quota_api_key"),
)


def _quota_message(failure: ProviderFailure) -> str | None:
    """402 额度不足 → 分级用户文案；非额度不足失败返回 None（渲染期回落码文案）。

    渠道级额度不足归 10003（暂时不可用、可重试），不套额度文案：换渠道后服务仍可能
    恢复，给用户看「额度不足，请充值」是误导。
    """

    if failure.http_status != 402 or failure.biz_code != int(BizCode.QUOTA_EXCEEDED):
        return None
    return quota_message(failure.upstream_code)


def quota_message(code: str | None) -> str:
    from ..i18n import get_current_locale, translate

    normalized = (code or "").upper()
    key = next(
        (key for prefix, key in _QUOTA_MESSAGE_KEYS if normalized.startswith(prefix)),
        "errors.invoke.quota_generic",
    )
    return translate(key, get_current_locale())


def _log_provider_failure(failure: ProviderFailure, *, attempts: int) -> None:
    from error_core.codes import code_name

    from ..i18n import get_current_locale

    logger.log(
        logging.ERROR if http_status_for(failure.biz_code) >= 500 else logging.WARNING,
        "invoke_provider_failure code=%s code_name=%s msg_locale=%s provider=%s "
        "upstream_status=%s upstream_code=%s channel_id=%s attempts=%s "
        "retryable=%s silent=%s source_service=model-service target_service=%s trace_id=%s",
        failure.biz_code,
        code_name(failure.biz_code),
        get_current_locale(),
        failure.provider,
        failure.http_status,
        failure.upstream_code,
        failure.channel_id,
        attempts,
        failure.retryable,
        failure.silent,
        failure.provider,
        get_trace_id(),
    )


def _failure_from_exception(
    exc: BaseException, *, attempts: int, provider: str | None = None, custom: bool = False
) -> InvokeFailure:
    """包内错误 → 门面失败：码面透传不再发明语义，文案过敏感过滤（供应商可能回显凭据）。"""
    from error_core.supplier import aggregate_channel_failures
    from redbear_model.providers.error_catalog import classify_provider_failure

    channel_id = _last_channel_id(exc)
    if isinstance(exc, ChannelSwitchExhaustedError):
        aggregated = aggregate_channel_failures(exc.failures)
        diagnostics = _channel_diagnostics(exc.failures, attempts=attempts)
        for failure in exc.failures:
            logger.warning(
                "invoke_channel_failure provider=%s upstream_status=%s upstream_code=%s "
                "channel_id=%s retryable=%s trace_id=%s",
                failure.provider,
                failure.http_status,
                failure.upstream_code,
                failure.channel_id,
                failure.retryable,
                get_trace_id(),
            )
        return InvokeFailure(
            code=(
                aggregated.biz_code
                if aggregated is not None
                else int(BizCode.NO_AVAILABLE_CHANNEL)
            ),
            message=diagnostics,
            detail=diagnostics,
            attempts=attempts,
            channel_id=channel_id,
            retryable=aggregated.retryable if aggregated is not None else False,
            silent=aggregated.silent if aggregated is not None else False,
        )
    status = _provider_status(exc)
    upstream_code = upstream_error_code(exc)
    # Classify only when the exception carries a status or upstream code: internal
    # faults on a resolved channel keep INTERNAL_ERROR instead of UPSTREAM_UNKNOWN.
    if provider and (status is not None or upstream_code is not None):
        failure = classify_provider_failure(
            provider, status, upstream_code, str(exc), channel_id
        )
        # 自定义连接丢弃上游错误正文，不能将无细分码的 402 降为参数错误。
        if custom and status == 402:
            failure = replace(failure, biz_code=int(BizCode.QUOTA_EXCEEDED), retryable=False)
        _log_provider_failure(failure, attempts=attempts)
        return InvokeFailure(
            code=failure.biz_code,
            message=SensitiveDataFilter.filter_string(failure.message),
            # 402 额度不足：msg 由上游 error_code 决定分级文案（不透传上游 message）；
            # error 仍是包含 provider/upstream_status/完整 BILLING_* 的诊断串。
            msg=_quota_message(failure),
            detail=format_failure_detail(
                failure, channel_id=channel_id, attempts=attempts
            ),
            attempts=attempts,
            channel_id=channel_id,
            retryable=failure.retryable,
            http_status=http_status_for(failure.biz_code),
            silent=failure.silent,
        )
    return InvokeFailure(
        code=_failure_code(exc),
        message=SensitiveDataFilter.filter_string(str(exc)),
        attempts=attempts,
        channel_id=channel_id,
    )


# ---------------- usage 归因 ----------------


def _usage_event(
    *,
    request: InvokeRequestBody,
    attribution: InvokeAttribution,
    tenant_id: uuid.UUID,
    config_id: uuid.UUID,
    channel_id: uuid.UUID | None,
    provider: ModelProvider,
    model_name: str,
    attempts: int,
    latency_ms: int,
    status: UsageStatus,
    error_type: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
) -> UsageEvent:
    return UsageEvent(
        source_service=attribution.source_service,
        tenant_id=tenant_id,
        config_id=config_id,
        channel_id=channel_id,
        provider=provider,
        model_name=model_name,
        capability=ModelType(request.type),
        stream=request.stream,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        latency_ms=latency_ms,
        status=status,
        error_type=error_type,
        attempts=max(1, attempts),
        request_id=attribution.request_id,
        resource_type=attribution.resource_type,
        resource_id=attribution.resource_id,
    )


async def _report_usage(event: UsageEvent) -> None:
    """旁路发射（§2.6）：XADD 走线程池（事件循环内直调阻塞，同 channel_registry GC#11），
    失败由 ``publish_usage_safely`` 兜底（计数 + 告警，绝不抛回业务）。"""

    await asyncio.to_thread(publish_usage_safely, usage_publisher, event)


async def _release_connection(db: AsyncSession) -> None:
    """配置解析后结束只读事务，把池连接还给连接池。

    解析是本门面唯一的 DB 阶段；不归还则每条在途流都钉住一条连接直到排流结束。
    会话是 ``expire_on_commit=False``，已加载行继续可读。失败仅告警，绝不抛回业务。
    """

    try:
        await db.commit()
    except Exception as exc:  # noqa: BLE001 - side-channel optimization
        logger.warning("invoke: db release failed error=%s", exc)


# ---------------- 门面 ----------------


async def invoke(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    request: InvokeRequestBody,
    attribution: InvokeAttribution,
    first_result_timeout_s: float | None = None,
    first_frame_timeout_s: float | None = None,
    idle_timeout_s: float | None = None,
    chunk_sink: asyncio.Queue[dict[str, Any]] | None = None,
    client_pool: ModelClientPool | None = None,
    platform: PlatformInference | None = None,
    probe: Literal["validation", "inspection"] | None = None,
    cooldown_sessionmaker: async_sessionmaker[AsyncSession] | None = None,
    media_poll_interval_s: float = _MEDIA_POLL_INTERVAL_S,
    media_poll_timeout_s: float = _MEDIA_POLL_TIMEOUT_S,
) -> InvokeOutcome:
    """单次 invoke：解析 → 选路/解密/调用 → 归因（终态旁路发射 usage）。失败抛 ``InvokeFailure``。

    终态（成功 / 已发起调用的失败）经部署域用量流 ``model:usage:<DB_NAME>`` 旁路发射；
    零尝试失败无调用事实，不发射
    （§2.6：发射失败仅计数告警，不影响调用返回）。

    ``client_pool`` = 进程级模型客户端池（端点注入 ``runtime.model_runtime.pool``）：
    缺省时各 runtime 自建 httpx 客户端，逐请求握手且绕过进程并发闸门。

    ``cooldown_sessionmaker`` = 熔断冷却落库会话工厂
    （端点注入 ``runtime.database.async_session``）：
    缺省时不置冷。放弃决策点（解密失败/瞬时耗尽/可换渠道）经 ``on_candidate_failure``
    零 IO 收集，``finally`` 后台落库 + 失效广播（best-effort，见 channel_cooldown）。

    ``first_result_timeout_s`` = 首块档超时（§2.9 服务侧第一档），**按候选生效**：
    超时归瞬时错误 → 同候选重试 → 仍失败则换渠道。非流式族（G1 embedding/rerank、G2 llm）
    的「首块」即整段结果，故该档等于单次调用上界——llm 档位较宽（见 config 的 llm 例外），
    慢响应超时后没有换渠道余量。流式族的「首块」= 连接 + 首个 chunk（``open_astream`` 在
    候选循环内 eager 拉出），换渠道/重试语义与非流式一致。

    ``first_frame_timeout_s`` = 首帧前总档（含选路/解密/换渠道），只包住「解析 + 首块」，
    **不包排流**（否则长回复被总档截断）；超时 → ``InvokeTimeout`` → 504。

    ``chunk_sink`` 非空 = llm 流式：增量经 ``_drain_stream`` 归一后推入有界队列（``await put``
    背压，宿主实时收帧），成功返回体是 ``{"usage_metadata": counts}``；``idle_timeout_s``
    是块间空闲档（每块重新起算）。

    ``media_poll_interval_s`` / ``media_poll_timeout_s`` = 媒体任务式轮询节奏（asr/video
    专用，其余族忽略）：候选调用内 submit 后按间隔轮询至完成，超 ``media_poll_timeout_s``
    抛 ``TimeoutError``（须小于媒体首块档，先于门面 wait_for 给出结构化超时）。
    """
    if not attribution.source_service.strip():
        raise InvokeFailure(
            code=BizCode.INVALID_PARAMETER,
            message="缺少来源标识 X-Model-Source（usage 归因必填）",
        )
    messages: list[BaseMessage] = []
    if isinstance(request, LLMInvokeRequest):
        try:
            messages = messages_from_wire(request.params.messages)
        except ValueError as exc:
            # 载荷还原失败是调用方契约违规（零尝试、不占候选、不发 usage）
            raise InvokeFailure(
                code=BizCode.INVALID_PARAMETER,
                message=f"messages 载荷非法: {SensitiveDataFilter.filter_string(str(exc))}",
            ) from exc
    run_family = _family_invoker(
        request, messages,
        client_pool=client_pool,
        media_poll_interval_s=media_poll_interval_s,
        media_poll_timeout_s=media_poll_timeout_s,
    )

    row = await ModelConfigRepository.get_by_id_async(
        db, request.config_id, tenant_id=tenant_id
    )
    if row is None:
        raise _not_found(request.config_id)
    try:
        entry = SOURCE.config_snapshot(row)
    except NoAvailableChannelError as exc:
        raise InvokeFailure(
            code=BizCode.INVALID_PARAMETER, message="连接未开放此模型类型或能力"
        ) from exc
    # 受管目录在解密通用渠道凭据前分流。未接入准入和定价时绝不回退到租户凭据。
    project_mode = entry.provider is ModelProvider.SPEEDBEAR and entry.custom_channel_id is None
    project_group = (
        entry.provider is ModelProvider.COMPOSITE
        and isinstance(request, (LLMInvokeRequest, EmbeddingInvokeRequest, RerankInvokeRequest))
        and any(
            m.provider == ModelProvider.SPEEDBEAR and m.model_config_id is None
            for m in entry.profile.members
        )
    )
    managed = project_group or (project_mode and (entry.is_public or row.model_id is not None))
    if probe == "inspection" and not (project_mode and entry.is_public):
        raise InvokeFailure(code=BizCode.FORBIDDEN, message="巡检仅允许受管公共模型")
    if managed and (
        not entry.is_active or entry.is_deprecated or entry.profile.type != request.type
    ):
        raise InvokeFailure(code=BizCode.INVALID_PARAMETER, message="模型已停用或请求类型不符")
    if entry.bound_group and (not entry.is_active or entry.profile.type != request.type):
        raise InvokeFailure(code=BizCode.INVALID_PARAMETER, message="分组已停用或请求类型不符")
    if entry.custom_channel_id is not None and not entry.is_legacy_channel:
        _check_custom_request(entry.profile, request)
    protected = isinstance(request, EmbeddingInvokeRequest) and entry.bound_group and not probe
    if protected:
        if entry.is_public or entry.tenant_id != tenant_id or request.params.input is None:
            raise InvokeFailure(code=BizCode.INVALID_PARAMETER, message="分组仅允许租户内文本向量")
        if entry.embedding_space is None and (
            request.params.purpose != "index"
            or "embedding_space" in (row.config or {})
            or (
                not entry.embedding_space_pending
                and await asyncio.to_thread(has_prior_use, tenant_id, row.id)
            )
        ):
            raise InvokeFailure(
                code=BizCode.RESOURCE_IN_USE, http_status=409, message="缺少可核实的建库依据"
            )
    cooldown_settings = current_settings()
    tracker = CooldownTracker(
        sessionmaker=cooldown_sessionmaker,
        enabled=cooldown_settings.model_channel_cooldown_enabled and not probe,
        seconds=cooldown_settings.model_channel_cooldown_seconds,
    )

    started = time.perf_counter()
    attempts = 0
    last_resolved: ResolvedModelConfig | None = None
    diagnostics = current_diagnostics()

    async def _call(
        resolved: ResolvedModelConfig, *, batch: EmbeddingParams | None = None,
        call: PlatformCall | None = None,
    ) -> Any:
        nonlocal attempts, last_resolved
        resolved = _materialize_default_base(resolved)
        if probe:
            options = resolved.runtime.model_copy(update={
                "max_retries": 0,
                "timeout_s": cooldown_settings.llm_timeout,
                "connect_timeout_s": cooldown_settings.model_validation_connect_timeout,
            })
            resolved = resolved.model_copy(update={"runtime": options})
        if resolved.protocol and entry.provider is ModelProvider.COMPOSITE:
            _check_custom_request(resolved.profile, request)
        attempts = call.begin_attempt() if call is not None else attempts + 1
        last_resolved = resolved
        if diagnostics is not None:
            diagnostics.start_candidate(resolved, attempts)
        try:
            invocation = (
                run_family(resolved)
                if batch is None
                else _invoke_embedding(
                    resolved,
                    batch,
                    client_pool=client_pool,
                    platform_batch=protected and resolved.provider is ModelProvider.SPEEDBEAR
                    and resolved.protocol is None,
                )
            )
            if first_result_timeout_s is None:
                return await invocation
            # 保留既有候选超时边界；诊断同时捕获取消，避免总截止绕过 Exception 日志。
            try:
                return await asyncio.wait_for(invocation, timeout=first_result_timeout_s)
            except TimeoutError as exc:
                raise TimeoutError(
                    f"first result timeout after {first_result_timeout_s:g}s"
                ) from exc
        except Exception as exc:
            if diagnostics is not None:
                diagnostics.emit("model_attempt_failed", logging.WARNING, error=exc)
            raise

    async def record_success(outcome: FallbackOutcome, result_data: dict[str, Any]) -> UsageEvent:
        latency_ms = int((time.perf_counter() - started) * 1000)
        status = UsageStatus.FALLBACK_SUCCEEDED if outcome.switched else UsageStatus.OK
        input_tokens, output_tokens = _result_tokens(result_data)
        usage_event = _usage_event(
            request=request,
            attribution=attribution,
            tenant_id=tenant_id,
            config_id=request.config_id,
            channel_id=outcome.resolved.channel_id,
            provider=outcome.resolved.provider,
            model_name=outcome.resolved.model_name,
            attempts=outcome.attempts,
            latency_ms=latency_ms,
            status=status,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
        if not probe:
            await _report_usage(usage_event)
        return usage_event

    async def record_failure(failure: InvokeFailure, error_type: str) -> None:
        if not probe and attempts and last_resolved is not None:
            # 已发起调用的失败要计数（告警面按 usage 的 failed 聚合）；零尝试失败无调用事实。
            # 归因取实际尝试的候选：入口 config 在组合链/换渠道下 provider/model_name 会落错列；
            # channel_id 优先聚合异常的末候选（exc.failures），terminal 异常无该属性时回落到
            # 实际尝试候选（否则失败事件丢渠道归因，与成功路径口径不一致）
            failure.usage_event = _usage_event(
                request=request,
                attribution=attribution,
                tenant_id=tenant_id,
                config_id=request.config_id,
                channel_id=failure.channel_id or last_resolved.channel_id,
                provider=last_resolved.provider,
                model_name=last_resolved.model_name,
                attempts=attempts,
                latency_ms=int((time.perf_counter() - started) * 1000),
                status=UsageStatus.FAILED,
                error_type=error_type,
            )
            await _report_usage(failure.usage_event)

    metered: UsageEvent | None = None

    async def _resolve_and_call() -> FallbackOutcome | InvokeOutcome:
        nonlocal metered

        def dispatch(candidates, invoke, *, before_attempt=None):
            if probe:
                candidates = candidates[:1]
            return run_candidate_fallback_async(
                candidates,
                invoke=invoke,
                entry=entry,
                tenant_id=tenant_id,
                cipher=cipher_from_env(),
                is_candidate_available=build_availability_hook(
                    candidates,
                    enabled=cooldown_settings.model_channel_cooldown_enabled and not probe,
                ),
                on_candidate_failure=tracker.record,
                before_attempt=before_attempt,
                max_attempts_per_channel=1 if probe else 3,
            )

        if managed:
            if not isinstance(
                request, (LLMInvokeRequest, EmbeddingInvokeRequest, RerankInvokeRequest)
            ) or (isinstance(request, LLMInvokeRequest) and request.stream and chunk_sink is None):
                raise InvokeFailure(
                    code=BizCode.SERVICE_UNAVAILABLE, message="平台推理暂不可用", retryable=False
                )
            routes = (
                await platform_candidates(db, entry, tenant_id) if project_group
                else [PlatformMember(entry, model_id=platform_model_id(row))]
            )
            from .platform_inference import PlatformCall, protected_write

            call = PlatformCall(
                db, tenant_id, entry.model_config_id, attribution, tracker,
                chunk_sink, idle_timeout_s, probe=probe,
            )

            space = entry.embedding_space
            # 调序后自备成员可能排在首位，仍须先核实原建库使用的平台绑定。
            if (
                protected and space is not None
                and str(space.get("member_ref")).startswith("speedbear/")
            ):
                original = await call.check_binding()
                if str(original.channel_id) != space.get("channel_id"):
                    raise InvokeFailure(code=BizCode.FORBIDDEN, message="原建库平台渠道不可用")
            index = 0

            async def send(batch: EmbeddingParams | None = None) -> FallbackOutcome | InvokeOutcome:
                nonlocal index
                private = partial(_call, call=call, batch=batch)
                start_at = index
                for index in range(start_at, len(routes)):
                    route = routes[index]
                    has_next = not probe and index + 1 < len(routes)
                    if space is not None and route.config is not None and route.channel is not None:
                        if not compatible(space, evidence(route.config, route.channel)):
                            if isinstance(route, PlatformMember):
                                await call.check_binding()
                            continue
                    if isinstance(route, PlatformMember):
                        if (
                            route.config is None or platform is None
                            or route.config.profile.type != entry.profile.type
                            or (project_group and batch is not None and route.channel is None)
                        ):
                            raise InvokeFailure(
                                code=BizCode.SERVICE_UNAVAILABLE,
                                message=route.reason or "平台模型不可用",
                                retryable=False,
                            )
                        result = await platform.invoke(
                            call, route.config, route.model_id,
                            batch if batch is not None else request.params,
                            messages, first_result_timeout_s, has_next=has_next,
                            skip_if_cooled=route.skip_if_cooled,
                        )
                        if result is not None:
                            return result
                        if call.previous is None:
                            continue
                    else:
                        await _release_connection(db)
                        try:
                            check = call.check_binding if call.binding is not None else None
                            outcome = await dispatch([route], private, before_attempt=check)
                        except ChannelSwitchExhaustedError:
                            if not has_next:
                                raise
                        else:
                            return replace(outcome, attempts=call.attempts, switched=call.switched)
                    call.switched = True
                if space is not None:
                    raise InvokeFailure(
                        code=BizCode.RESOURCE_IN_USE, http_status=409, message="没有兼容的向量成员"
                    )
                raise _not_found(request.config_id)

            try:
                if not isinstance(request, EmbeddingInvokeRequest) or request.params.input is None:
                    return await send()
                inputs = request.params.input
                size = cooldown_settings.embedding_batch_size
                vectors = []
                for start in range(0, len(inputs), size):
                    # 受保护分组要等建库依据复核完成才能确认业务成功。
                    call.more_batches = protected or start + size < len(inputs)
                    call.batch_index = start // size + 1
                    result = await send(EmbeddingParams(input=inputs[start : start + size]))
                    data = result.data if isinstance(result, InvokeOutcome) else result.result
                    rows = data["vectors"]
                    if project_group:
                        route = routes[index]
                        assert route.config is not None and route.channel is not None
                        if protected:
                            space = await confirm_embedding_space(
                                db, entry, FailoverCandidate(route.config, route.channel),
                                len(rows[0]), indexing=request.params.purpose != "retrieval",
                            )
                            if space is None:
                                raise InvokeFailure(
                                    code=BizCode.RESOURCE_IN_USE, http_status=409,
                                    message="分组建库依据已变化，拒绝交付向量",
                                )
                        elif space is None:
                            space = evidence(route.config, route.channel)
                            space["dimensions"] = len(rows[0])
                    if vectors and len(rows[0]) != len(vectors[0]):
                        raise InvokeFailure(
                            code=BizCode.SERVICE_UNAVAILABLE, message="向量维度不一致"
                        )
                    vectors.extend(rows)
                data = _embedding_data(vectors)
                if isinstance(result, InvokeOutcome):
                    if call.previous is not None:
                        await protected_write(call.end_previous(success=True))
                    return replace(result, data=data)
                return replace(result, result=data)
            except InvokeFailure as failure:
                if call.previous is not None:
                    failure.usage_event = await protected_write(call.end_previous())
                    failure.attempts = call.attempts
                    failure.channel_id = failure.usage_event.channel_id
                elif failure.usage_event is None and last_resolved is not None:
                    failure.attempts = attempts
                    failure.channel_id = last_resolved.channel_id
                    await record_failure(failure, "ChannelSwitchExhaustedError")
                raise
            finally:
                if call.previous is not None:
                    await protected_write(call.end_previous())

        if entry.provider is ModelProvider.COMPOSITE:
            resolved_with_plan = await resolve_composite_plan_async(db, row, tenant_id=tenant_id)
        else:
            resolved_with_plan = await resolve_config_plan_async(
                db, request.config_id, tenant_id, config_row=row, require_manual=project_mode
            )
        if resolved_with_plan is None:
            raise _not_found(request.config_id)
        plan = resolved_with_plan.plan
        await _release_connection(db)

        candidates = plan.candidates
        if not isinstance(request, EmbeddingInvokeRequest) or not (
            protected or (entry.custom_channel_id is not None and not entry.is_legacy_channel)
        ):
            return await dispatch(candidates, _call)

        texts = request.params.input
        assert texts
        size = (
            cooldown_settings.embedding_batch_size
            if any(
                c.channel.text_embeddings or c.config.provider is ModelProvider.SPEEDBEAR
                for c in candidates
            )
            else len(texts)
        )
        vectors = []
        for start in range(0, len(texts), size):
            batch = EmbeddingParams(input=texts[start : start + size])
            outcome = await dispatch(candidates, partial(_call, batch=batch))
            rows = outcome.result["vectors"]
            if protected:
                # 每批平台调用独立计量，后续建库核对拒绝也不能丢失已产生的实耗。
                metered = None
                if (
                    outcome.resolved.provider is ModelProvider.SPEEDBEAR
                    and outcome.resolved.protocol is None
                ):
                    metered = await record_success(outcome, outcome.result)
                winner = next(
                    c
                    for c in candidates
                    if c.channel.id == outcome.resolved.channel_id
                    and c.anchor == outcome.resolved.model_name
                )
                space = await confirm_embedding_space(
                    db, entry, winner, len(rows[0]), indexing=request.params.purpose != "retrieval"
                )
                if space is None:
                    raise InvokeFailure(
                        code=BizCode.RESOURCE_IN_USE,
                        http_status=409,
                        message="分组建库依据已变化，拒绝交付向量",
                        usage_event=metered,
                    )
                candidates = tuple(
                    c for c in candidates if compatible(space, evidence(c.config, c.channel))
                )
            if vectors and len(rows[0]) != len(vectors[0]):
                raise InvalidProviderResponseError("embedding", "inconsistent vector dimensions")
            vectors.extend(rows)
        if not protected and request.params.purpose != "retrieval":
            # 单模型只有一条专用渠道。全部拆批成功后才记一次建库历史。
            if not await record_custom_index(db, candidates[0]):
                raise InvokeFailure(
                    code=BizCode.STATE_CONFLICT,
                    http_status=409,
                    message="建库模型已变更，请重新构建",
                )
        return replace(
            outcome,
            attempts=attempts,
            result=_embedding_data(vectors),
        )

    try:
        if first_frame_timeout_s is None:
            outcome = await _resolve_and_call()
        else:
            # 首帧前总档只包住「解析 + 首块」：排流在档外，长回复不被截断
            try:
                outcome = await asyncio.wait_for(
                    _resolve_and_call(), timeout=first_frame_timeout_s
                )
            except TimeoutError as exc:
                raise InvokeTimeout(
                    f"首帧超时（>{first_frame_timeout_s:g}s 未产出）"
                ) from exc
        if isinstance(outcome, InvokeOutcome):
            return outcome
        if chunk_sink is None:
            result_data: dict[str, Any] = outcome.result
        else:
            from .invoke_runner import upstream_finished

            upstream_finished()
            if diagnostics is not None:
                diagnostics.stage = "stream_read"
            result_data = await _drain_stream(
                outcome.result, chunk_sink, idle_timeout_s=idle_timeout_s
            )
    except InvokeFailure:
        raise
    except Exception as error:
        exc = error
        # 兼容上游可能以 HTTP 200 或 SSE error 回显完整凭据，SDK 会将正文写入异常。
        if last_resolved is not None and last_resolved.protocol:
            if last_resolved.api_key.get_secret_value() in str(error):
                exc = InvalidProviderResponseError("custom", "upstream error")
        logger.warning(
            "invoke failed for config %s (type=%s, attempts=%s): %s",
            request.config_id,
            request.type,
            attempts,
            (
                diagnostics.failure_message(exc)
                if diagnostics
                else SensitiveDataFilter.filter_string(str(exc))
            ),
        )
        if isinstance(exc, InvokeTimeout):
            failure = InvokeFailure(
                code=BizCode.SERVICE_UNAVAILABLE,
                message=SensitiveDataFilter.filter_string(str(exc)),
                http_status=504,
                attempts=attempts,
                # 超时无聚合异常的 failures 可取：渠道归因取实际最后尝试的候选（排流超时时
                # 即胜出候选），与失败 usage 口径一致
                channel_id=(
                    last_resolved.channel_id if last_resolved is not None else None
                ),
            )
        else:
            failure = _failure_from_exception(
                exc,
                attempts=attempts,
                provider=last_resolved.provider.value if last_resolved is not None else None,
                custom=last_resolved is not None and last_resolved.protocol is not None,
            )
        await record_failure(failure, type(exc).__name__)
        raise failure from error
    finally:
        # 成功/耗尽/取消三路径统一落库：后台任务写入 + 失效广播（best-effort）
        tracker.flush()

    event = metered or await record_success(outcome, result_data)
    return InvokeOutcome(data=result_data, status=event.status, usage_event=event)


__all__ = ["InvokeAttribution", "InvokeFailure", "InvokeOutcome", "invoke"]
