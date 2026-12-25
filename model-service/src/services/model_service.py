"""模型配置服务（管理面 + 运行期壳）。

M7 机械移植自老单体 ``app/services/model_service.py``，按 D-M7-7 做 **v2-only 裁剪**：

- 删除 ``MODEL_CHANNEL_RESOLUTION`` 开关与三档语义（``resolution_mode`` / 兜底计数），
  渠道解析恒走 ``model_channels``（``channel_registry``）
- 删除旧表 key 选择（``_select_legacy_key`` / ``_stamp_profile_columns``）与 speedbear
  公共模型旧读路径（``_is_public_speedbear_model`` / ``_build_speedbear_runtime_api_key*``，
  绑定读取属企业语义，M7-5 经 ``enterprise-extensions`` 注入）
- 删除旧表用量计数写路径（D14 退役；计量在 M9 落 ``model_usage_records``）

运行期 async 面（``get_*_async`` / ``*_bridge_async``）随文件保留，供 M8 内部运行面
端点接线；管理面 27 端点只用同步面。

事务边界在调用方（本层 ``commit`` 仅管理面写路径，与宿主逐行一致）。
"""
from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
import uuid
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from pydantic import SecretStr
from redbear_model.bindings.client import Rejected, Unavailable
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from redbear_model import (
    ChannelSnapshot,
    CredentialDecryptError,
    FailoverPlan,
    ModelConfigDeprecatedError,
    ModelConfigInactiveError,
    RedBearModelError,
    ResolvedModelConfig,
    SpeedbearChannelMissingError,
)

from redbear_model.contracts import protected_embedding, requires_bound_routing
from redbear_model.runtime.client_pool import ModelClientPool

from ..api.dependencies import Principal
from ..config import current_settings
from ..errors import BizCode, BusinessException
from ..infrastructure.model_provider_config import (
    get_default_provider_api_base,
    is_local_deployment_provider,
    require_provider_supports_model_type,
    validate_api_base_against_default,
)
from ..infrastructure.redis_cache import (
    CACHE_MISS,
    get_json_async,
    invalidate_runtime_model_info,
    invalidate_runtime_model_info_batch,
    invalidate_workspace_model_options,
    set_json_async,
)
from ..models.models_model import (
    LLM_FAMILY_TYPES,
    ModelBase,
    ModelConfig,
    ModelType,
    ModelProvider,
)
from ..repositories.model_repository import (
    ModelBaseRepository,
    ModelConfigRepository,
)
from ..schemas import model_schema
from ..schemas.runtime_model_key import RuntimeModelKey
from ..schemas.model_schema import (
    ModelConfigCreate,
    ModelConfigQuery,
    ModelConfigQueryNew,
    ModelConfigUpdate,
    ModelInfo,
)
from ..sensitive import SensitiveDataFilter
from ..utils.datetime_utils import utcnow_naive
from .channel_registry import (
    notify_channel_change,
    candidate_channels_batch_sync,
    candidate_channels_sync,
    resolve_composite_plan_async,
    resolve_composite_plan_sync,
    resolve_config_plan_async,
    resolve_config_plan_sync,
    to_profile,
)
from .channel_service import ChannelService
from .composite_members import management_views, resolve_new_members
from .custom_references import check_references
from .custom_connection import bind_catalog_model
from .embedding_space import has_prior_use
from .model_impact_service import collect_model_impact
from .platform_probe import TEST_DOCUMENTS, ProbeContext
from .model_profile_view import (
    normalize_type,
    wire_model_base,
    wire_model_config,
    write_columns,
)

if TYPE_CHECKING:
    from redbear_model import ImageEmbeddingContent

logger = logging.getLogger(__name__)

# 连接建立失败标记：只有这些故障才提示"地址不可达/网络不通"。
_CONNECT_ERROR_MARKERS = (
    "connecttimeout",
    "connecterror",
    "connection refused",
    "failed to establish a new connection",
    "could not connect",
    "name resolution",
    "nodename nor servname",
    "network is unreachable",
    "no route to host",
    "endpointconnectionerror",
)

# 响应读取超时标记：提示"模型响应超时"（慢模型/上游拥塞），不冤枉地址。
_READ_TIMEOUT_MARKERS = (
    "readtimeout",
    "read timeout",
    "apitimeouterror",
    "timeouterror",
    "timed out",
    "timeout",
)

# 其余连接类故障（连接被重置/重试耗尽等）：中性提示"连接异常中断"，不再断言地址不可达。
# 覆盖 requests 与 botocore（Max retries exceeded / EndpointConnectionError）。
_CONNECTIVITY_ERROR_MARKERS = (
    "connection error",
    "connection reset",
    "max retries exceeded",
    "connecterror",
)

# 认证类故障标记：openai SDK 以异常类名（AuthenticationError）暴露；dashscope 原生链路
# （embedding 的 DashScopeEmbeddings 抛 ValueError、rerank 的 _dashscope_error_message 抛
# RuntimeError）只带 "status_code: 401 \n code: InvalidApiKey \n message: ..." 文本，
# 无专用异常类，故补文本标记；qwen3-vl 多模态适配器（redbear_model）同带
# "status_code: <code>"（见该包 dashscope_multimodal_embedding/rerank 适配器）。
_AUTH_ERROR_MARKERS = (
    "authentication",
    "invalidapikey",
    "invalid api-key",
    "invalid api key",
    "incorrect api key",
    "invalid_api_key",
    "status_code: 401",
    "unauthorized",
)

# 探活只求快速暴露配置错误：connect 独立预算，read 对齐真实调用面（LLM_TIMEOUT）。
def _validation_read_timeout() -> float:
    return current_settings().llm_timeout


def _validation_connect_timeout() -> float:
    return current_settings().model_validation_connect_timeout


def _exception_chain_text(exc: BaseException) -> str:
    """拼接异常因果链（最多 8 层）：openai SDK 会把底层 httpx 异常挂在 __cause__ 上。"""
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and len(parts) < 8 and id(current) not in seen:
        seen.add(id(current))
        parts.append(f"{type(current).__name__} {current}".lower())
        current = current.__cause__ or current.__context__
    return " ".join(parts)


def _connectivity_failure_kind(exc: BaseException) -> str | None:
    text = _exception_chain_text(exc)
    if any(marker in text for marker in _CONNECT_ERROR_MARKERS):
        return "connect"
    if any(marker in text for marker in _READ_TIMEOUT_MARKERS):
        return "read_timeout"
    if any(marker in text for marker in _CONNECTIVITY_ERROR_MARKERS):
        return "interrupted"
    return None


# Provider quota-exhaustion markers, aligned with the monolith's
# app/utils/llm_error_utils.py _QUOTA_PHRASES; "insufficient_quota" is added
# because OpenAI delivers it as a RateLimitError/429 and it must win over the
# rate-limit branch below.
_QUOTA_ERROR_MARKERS = (
    "arrearage",
    "欠费",
    "余额不足",
    "额度不足",
    "insufficient balance",
    "insufficient quota",
    "insufficient_quota",
    "insufficient credit",
    "quota exceeded",
    "quota exhausted",
    "billing limit",
    "credit balance",
    "out of funds",
)

# Channel-level quota prefixes are channel capacity/routing failures: the
# runtime classifies them as transient 10003, not user quota exhaustion.
_CHANNEL_QUOTA_PREFIXES = ("billing_channel_", "endpoint_no_channel_quota")

_STATUS_CODE_TEXT = re.compile(r"(?:status_code|error code):\s*(\d{3})\b", re.IGNORECASE)


def _provider_status_code(exc: BaseException) -> int | None:
    """Extract the provider HTTP status from the exception chain, text as fallback."""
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
    match = _STATUS_CODE_TEXT.search(str(exc))
    return int(match.group(1)) if match else None


def _is_quota_failure(exc: BaseException) -> bool:
    text = _exception_chain_text(exc)
    if any(prefix in text for prefix in _CHANNEL_QUOTA_PREFIXES):
        return False
    if any(marker in text for marker in _QUOTA_ERROR_MARKERS):
        return True
    return _provider_status_code(exc) == 402


_MODEL_VALIDATION_CONFIG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_MODEL_VALIDATION_KEY_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_MODEL_VALIDATION_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")
_MODEL_VALIDATION_IMAGE_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAE0lEQVR4nGP8//8/AwMDEwMYAAAkBgMBXaJOiAAAAABJRU5ErkJggg=="
)
_MODEL_VALIDATION_IMAGE_BYTES = len(
    base64.b64decode(_MODEL_VALIDATION_IMAGE_DATA_URI.partition(",")[2])
)
_ASR_PROBE_AUDIO_URL = "https://dashscope.oss-cn-beijing.aliyuncs.com/audios/welcome.mp3"
_ASR_PROBE_TIMEOUT_MS = 10_000
# ASR 提交探针失败分档：按状态码映射用户可读原因（文案对齐 LLM 活体验证口径）；
# 未收录码回退"被拒绝"，5xx 单列上游异常，一律不回显供应商原始文本。
_ASR_PROBE_REJECTION_COPY = {
    400: "无效请求: 请确认模型名称与参数是否正确",
    401: "认证失败: API Key 无效或已过期",
    403: "认证失败: API Key 无效或已过期",
    404: "模型不存在: 请确认模型名称",
    429: "请求频率限制: 已超过 API 调用限制",
}


def _enum_value(value: Any) -> str:
    return str(getattr(value, "value", value)).lower()


def _shared_validation_config(
    *,
    model_name: str,
    provider: str,
    api_key: str,
    api_base: str | None,
    model_type: str,
    input_modalities: list | None = None,
    output_modalities: list | None = None,
    features: list | None = None,
) -> ResolvedModelConfig:
    """即席凭据 → 契约 ``ResolvedModelConfig``（活体验证专用，不落库、不留痕）。

    身份三件套用哨兵 UUID（用量事件侧无 config 可归属）；connect 10s 快速失败、
    read 对齐调用面预算（LLM_TIMEOUT）、零重试（验证不放大供应商侧压力）。
    """
    from redbear_model import ModelProfile as ContractModelProfile
    from redbear_model import ModelProvider as ContractModelProvider
    from redbear_model import ModelRuntimeOptions

    shared_provider = ContractModelProvider(_enum_value(provider))
    # 渠道域（provider 级）探活 api_base 恒空：物化 provider 公共基地址（与 invoke 面
    # `_materialize_default_base` 同口径），否则 OpenAI 兼容面落到 SDK 默认 api.openai.com。
    # 本地部署 provider 无默认地址保持空允许下游响亮失败；文案 official 展示即此值。
    effective_base_url = api_base or get_default_provider_api_base(provider, model_type)
    return ResolvedModelConfig(
        model_config_id=_MODEL_VALIDATION_CONFIG_ID,
        key_id=_MODEL_VALIDATION_KEY_ID,
        tenant_id=_MODEL_VALIDATION_TENANT_ID,
        provider=shared_provider,
        model_name=model_name,
        api_key=SecretStr(api_key),
        base_url=effective_base_url,
        profile=ContractModelProfile.from_stored_fields(
            model_id=_MODEL_VALIDATION_CONFIG_ID,
            tenant_id=_MODEL_VALIDATION_TENANT_ID,
            type=_enum_value(model_type),
            provider=shared_provider,
            input_modalities=tuple(_enum_value(item) for item in (input_modalities or [])),
            output_modalities=tuple(_enum_value(item) for item in (output_modalities or [])),
            features=tuple(_enum_value(item) for item in (features or [])),
        ),
        runtime=ModelRuntimeOptions(
            timeout_s=_validation_read_timeout(),
            connect_timeout_s=_validation_connect_timeout(),
            max_retries=0,
        ),
    )


def _load_stored_config_row(
    db: Session,
    model_config_id: uuid.UUID,
    tenant_id: uuid.UUID | None,
) -> ModelConfig:
    """既有配置行读取（租户过滤 = 本租户或公开，与 invoke 门面同口径）。"""
    if tenant_id is None:
        raise BusinessException("缺少租户上下文", BizCode.INVALID_PARAMETER)
    row = ModelConfigRepository.get_by_id(db, model_config_id, tenant_id=tenant_id)
    if row is None:
        raise BusinessException(
            f"模型配置不存在或无权访问: {model_config_id}", BizCode.MODEL_NOT_FOUND
        )
    return row


def _embedding_result(vectors: list, test_message: str, start_time: float) -> dict[str, Any]:
    elapsed_time = time.time() - start_time

    return {
        "valid": True,
        "message": "Embedding 模型配置验证成功",
        "response": f"成功生成 {len(vectors)} 个向量，维度: {len(vectors[0]) if vectors else 0}",
        "elapsed_time": elapsed_time,
        "usage": {
            "input_tokens": len(test_message),
            "vector_count": len(vectors),
            "vector_dimension": len(vectors[0]) if vectors else 0
        },
        "error": None
    }


def _rerank_result(results: list, query: str, start_time: float) -> dict[str, Any]:
    documents = TEST_DOCUMENTS
    elapsed_time = time.time() - start_time

    return {
        "valid": True,
        "message": "Rerank 模型配置验证成功",
        "response": f"成功对 {len(documents)} 个文档进行重排序，返回 top {len(results) if results else 0} 结果",
        "elapsed_time": elapsed_time,
        "usage": {
            "query_length": len(query),
            "document_count": len(documents),
            "result_count": len(results) if results else 0
        },
        "error": None
    }


def _resolve_stored_probe_inputs(
    db: Session,
    row: ModelConfig,
    tenant_id: uuid.UUID,
    context: ProbeContext | None,
) -> Dict[str, Any]:
    """既有配置 → 探活入参（凭据与能力列一律取服务内存储值，明文不出宿主边界）。

    失败按 HTTP 错误码分档（无可用凭据 4012 / 解密失败 4014 / SpeedBear 缺绑 4013
    原样抛出），供宿主校验类路径按码映射为 `no_api_key` / `verify_failed`。

    """
    if normalize_type(row.type) in ("llm", "embedding", "rerank") and (
        row.provider == ModelProvider.SPEEDBEAR
        or (
            row.provider == ModelProvider.COMPOSITE
            and any(m.provider == ModelProvider.SPEEDBEAR for m in to_profile(row).members)
        )
    ):
        if context is None or context.principal.tenant_id != tenant_id:
            raise BusinessException("缺少可信试调主体", BizCode.FORBIDDEN)
        return {"probe": context, "config_id": row.id, "provider": row.provider}
    # 渠道解析（解密/选路）在服务内完成；4013/4014 由 helper 内部抛出透传
    key = ModelApiKeyService.get_available_api_key(db, row.id, tenant_id)
    if key is None:
        raise BusinessException(
            "模型配置当前无可用渠道凭据", BizCode.NO_AVAILABLE_CHANNEL
        )
    plan = key.failover_plan
    return {
        "is_legacy_channel": bool(plan and plan.candidates[0].config.is_legacy_channel),
        "custom_channel": plan.candidates[0].channel if plan and plan.candidates[0].channel.protocol else None,
        "model_name": key.model_name,
        "provider": key.provider,
        "api_key": key.api_key,
        "api_base": key.api_base,
        "input_modalities": list(key.input_modalities or []),
        "output_modalities": list(key.output_modalities or []),
        "features": list(key.features or []),
    }


def is_asr_model(model_type: str) -> bool:
    return _enum_value(model_type) == _enum_value(ModelType.ASR)


def _require_asr_model_configuration(provider: str, model_type: str) -> None:
    if not is_asr_model(model_type):
        raise BusinessException("ASR 模型类型不匹配", BizCode.INVALID_PARAMETER)
    if _enum_value(provider) != "dashscope":
        raise BusinessException("ASR 模型当前仅支持 DashScope", BizCode.INVALID_PARAMETER)


def _require_asr_api_base(api_base: str | None) -> None:
    from redbear_model.providers.dashscope_asr import (
        resolve_dashscope_asr_base_address,
    )

    try:
        resolve_dashscope_asr_base_address(api_base)
    except ValueError:
        raise BusinessException(
            "ASR API Base URL 必须是 DashScope 根路径：/api/v1、"
            "/compatible-mode/v1 或 /compatible-api/v1",
            BizCode.INVALID_PARAMETER,
        ) from None


def _asr_probe_failure_reason(exc: Any) -> str:
    """探针失败原因分档：无状态码按网络错误；其余按状态码映射，5xx 单列上游异常。"""
    if exc.status_code is None:
        return "ASR 提交探针网络错误"
    copy = _ASR_PROBE_REJECTION_COPY.get(exc.status_code)
    if copy is not None:
        return copy
    if exc.status_code >= 500:
        return f"ASR 上游服务异常 (HTTP {exc.status_code})，请稍后重试"
    return f"ASR 提交探针被拒绝 (HTTP {exc.status_code})"


async def _probe_asr_submission(
    *,
    model_name: str,
    provider: str,
    api_key: str,
    api_base: str | None,
    input_modalities: list | None = None,
    output_modalities: list | None = None,
    features: list | None = None,
) -> None:
    """ASR 提交探针：真实 submit 一步，受理即通过（不轮询、不取结果）。

    endpoint 与运行期同口径（自填 api_base 优先、空回落 provider 默认）；
    失败映射 400 语义，按状态码分档文案且不回显原始异常文本（transport 异常
    可能含签名 URL）；失败同时记服务端日志（仅异常类型与安全标识）。
    """
    from redbear_model.errors import (
        MediaCallTimeoutError,
        MediaProviderError,
        ModelSubmissionUncertainError,
    )
    from redbear_model.media_contracts import AudioTranscriptionRequest, MediaCallOptions
    from redbear_model.runtime import RedBearAudioTranscriber

    shared_config = _shared_validation_config(
        model_name=model_name,
        provider=provider,
        api_key=api_key,
        api_base=api_base,
        model_type="asr",
        input_modalities=input_modalities,
        output_modalities=output_modalities,
        features=features,
    )
    runtime = RedBearAudioTranscriber(
        shared_config, options=MediaCallOptions(call_timeout_ms=_ASR_PROBE_TIMEOUT_MS)
    )
    try:
        await runtime.asubmit(AudioTranscriptionRequest(file_url=_ASR_PROBE_AUDIO_URL))
    except (ModelSubmissionUncertainError, MediaCallTimeoutError) as exc:
        # 子类先于 MediaProviderError 分档：两者均继承自它
        logger.error("ASR 提交探针失败 - 类型: %s", type(exc).__name__)
        raise BusinessException(
            "模型配置验证失败: ASR 提交探针超时", BizCode.INVALID_PARAMETER
        ) from None
    except MediaProviderError as exc:
        logger.error(
            "ASR 提交探针失败 - 类型: %s, 状态码: %s, 供应商错误码: %s",
            type(exc).__name__,
            exc.status_code,
            exc.provider_code,
        )
        raise BusinessException(
            f"模型配置验证失败: {_asr_probe_failure_reason(exc)}",
            BizCode.INVALID_PARAMETER,
        ) from None
    except Exception as exc:
        logger.error("ASR 提交探针失败 - 类型: %s", type(exc).__name__)
        raise BusinessException(
            "模型配置验证失败: ASR 提交探针失败", BizCode.INVALID_PARAMETER
        ) from None
    finally:
        await runtime.aclose()


def _reject_asr_composite(model_type: ModelType | str | None) -> None:
    if model_type is not None and is_asr_model(model_type):
        raise BusinessException("ASR 模型暂不支持组合配置", BizCode.INVALID_PARAMETER)


def _assert_plaza_entry_absent(
    db: Session,
    *,
    name: str | None,
    provider: str | None,
    model_type: str | None,
    source_base_id: uuid.UUID | None = None,
) -> None:
    """入口守卫：(name, provider, type) 命中广场未下线基础模型 → 引导走模型广场添加。

    已下线（is_deprecated）放行——平台不再提供，允许自带渠道自建；
    `source_base_id` 命中的 base 是本行来源（广场添加而来），不拦。
    """
    base = ModelBaseRepository.get_by_name_provider_type(
        db, (name or "").strip(), provider, normalize_type(model_type)
    )
    if base is None or base.is_deprecated or base.id == source_base_id:
        return
    raise BusinessException(
        f"模型 '{base.name}' 已收录在模型广场，请从模型广场添加",
        BizCode.MODEL_AVAILABLE_IN_PLAZA,
        context={"model_base_id": str(base.id)},
    )


def _validation_image() -> "ImageEmbeddingContent":
    from redbear_model import ImageEmbeddingContent

    return ImageEmbeddingContent(
        media_type="image/png",
        data_uri=_MODEL_VALIDATION_IMAGE_DATA_URI,
        decoded_bytes=_MODEL_VALIDATION_IMAGE_BYTES,
    )


async def _validate_qwen3_vl_embedding(
    config: "ResolvedModelConfig",
    test_message: str,
    started_at: float,
) -> dict[str, Any]:
    from redbear_model import EmbeddingPurpose, EmbeddingRequest, TextEmbeddingContent
    from redbear_model.runtime import RedBearEmbeddings

    embedding = RedBearEmbeddings(config)
    try:
        result = await embedding.aembed_contents(
            EmbeddingRequest(
                purpose=EmbeddingPurpose.RETRIEVAL,
                contents=(TextEmbeddingContent(text=test_message), _validation_image()),
            )
        )
    finally:
        await embedding.aclose()
    usage = dict(result.usage)
    usage.update(vector_count=1, vector_dimension=result.dimension)
    return {
        "valid": True,
        "message": "Embedding 模型配置验证成功",
        "response": f"成功生成 1 个融合向量，维度: {result.dimension}",
        "elapsed_time": time.time() - started_at,
        "usage": usage,
        "error": None,
    }


async def _validate_qwen3_vl_rerank(
    config: "ResolvedModelConfig",
    started_at: float,
) -> dict[str, Any]:
    from redbear_model import RerankCandidateView
    from redbear_model.runtime import RedBearRerank

    rerank = RedBearRerank(config)
    views = (
        RerankCandidateView(chunk_index=0, kind="text", content="测试文本候选"),
        RerankCandidateView(
            chunk_index=1,
            kind="image",
            image_index=0,
            content=_MODEL_VALIDATION_IMAGE_DATA_URI,
        ),
    )
    try:
        results = await rerank.arerank_multimodal(
            _validation_image(),
            views,
            top_n=len(views),
        )
    finally:
        await rerank.aclose()
    return {
        "valid": True,
        "message": "Rerank 模型配置验证成功",
        "response": f"成功完成多模态重排序，返回 {len(results)} 个结果",
        "elapsed_time": time.time() - started_at,
        "usage": {"document_count": len(views), "result_count": len(results)},
        "error": None,
    }


def _require_api_base_for_local_provider(provider: ModelProvider | str, api_base: Optional[str]) -> None:
    """本地部署提供商必须显式配置实际服务地址。"""
    if is_local_deployment_provider(provider) and not (
        isinstance(api_base, str) and api_base.strip()
    ):
        raise BusinessException(
            f"模型配置验证失败: 本地部署提供商 {getattr(provider, 'value', provider)} 必须配置 API Base URL",
            BizCode.INVALID_PARAMETER,
        )


def _require_wellformed_api_base(
    provider: ModelProvider | str,
    api_base: Optional[str],
    model_type: str | None = None,
) -> None:
    """非空 api_base 必须是 http(s):// 开头的完整地址（留空合法，走默认）。

    bedrock 例外：其 api_base 承载 AWS region（如 us-east-1，映射 region_name），非 URL。
    """
    provider_name = str(getattr(provider, "value", provider)).lower()
    if provider_name == ModelProvider.BEDROCK.value:
        from redbear_model.providers.bedrock import resolve_bedrock_region

        try:
            resolve_bedrock_region(api_base)
        except ValueError as exc:
            raise BusinessException(str(exc), BizCode.INVALID_PARAMETER) from exc
        return
    if not (isinstance(api_base, str) and api_base.strip()):
        return
    parsed = urlparse(api_base.strip())
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return
    default = get_default_provider_api_base(provider, model_type)
    hint = f"；如需使用官方地址请留空（默认 {default}）" if default else ""
    raise BusinessException(
        f"模型配置验证失败: API Base URL 格式不正确：需要以 http:// 或 https:// 开头的完整地址{hint}",
        BizCode.INVALID_PARAMETER,
    )


def _require_wellformed_bedrock_credential(
    provider: ModelProvider | str, api_key: Optional[str]
) -> None:
    """bedrock 的 api_key 约定为 access_key_id:secret_access_key（缺任一半，运行时
    ChatBedrock 构造期抛 pydantic ValidationError，报错原文不可读，故提前拦截）。"""
    provider_name = str(getattr(provider, "value", provider)).lower()
    if provider_name != ModelProvider.BEDROCK.value:
        return
    if not (isinstance(api_key, str) and api_key.strip()):
        return
    access_key_id, sep, secret = api_key.strip().partition(":")
    if sep and access_key_id.strip() and secret.strip():
        return
    raise BusinessException(
        "模型配置验证失败: Bedrock 的 API Key 格式不正确：需要按 access_key_id:secret_access_key 填写"
        "（英文冒号分隔，两者都不可为空）",
        BizCode.INVALID_PARAMETER,
    )


def _require_supported_api_base(
    provider: ModelProvider | str,
    api_base: Optional[str],
    model_type: str,
) -> None:
    """运行时不读取自定义 api_base 的组合，只允许留空或官方基地址。"""
    error = validate_api_base_against_default(provider, api_base, model_type)
    if error:
        raise BusinessException(
            f"模型配置验证失败: {error}", BizCode.INVALID_PARAMETER
        )


def _model_option_cache_state(model: ModelConfig) -> tuple[uuid.UUID | None, bool]:
    provider = getattr(model.provider, "value", model.provider)
    public_speedbear = (
        provider == ModelProvider.SPEEDBEAR.value and bool(model.is_public)
    )
    return model.tenant_id, public_speedbear


def _invalidate_model_option_states(*states: tuple[uuid.UUID | None, bool]) -> bool:
    return invalidate_workspace_model_options(
        (tenant_id for tenant_id, _ in states),
        public_catalog_changed=any(is_public for _, is_public in states),
    )


def _model_base_configs(db: Session, model_base_id: uuid.UUID) -> list[ModelConfig]:
    return db.query(ModelConfig).filter(ModelConfig.model_id == model_base_id).all()


def _invalidate_model_base_caches(configs: Sequence[ModelConfig]) -> bool:
    """基础模型弃用态变更后：清运行期模型缓存（按租户精确删）与工作空间模型选项缓存。"""
    if not configs:
        return True
    config_ids = [config.id for config in configs]
    invalidate_runtime_model_info_batch(config_ids)
    by_tenant: dict[uuid.UUID, list[uuid.UUID]] = {}
    for config in configs:
        if config.tenant_id is not None:
            by_tenant.setdefault(config.tenant_id, []).append(config.id)
    for tenant_id, ids in by_tenant.items():
        invalidate_runtime_model_info_batch(ids, tenant_id)
    return _invalidate_model_option_states(*[_model_option_cache_state(config) for config in configs])


def _probe_availability(
    db: Session, rows: Sequence[ModelConfig], tenant_id: uuid.UUID | None
) -> dict[uuid.UUID, bool]:
    """批量渠道可用性探测（列表页固定 ≤3 次查询）；tenant_id 缺失（公共目录）时不探测。"""
    if tenant_id is None or not rows:
        return {}
    return {
        row_id: bool(chain)
        for row_id, chain in candidate_channels_batch_sync(db, rows, tenant_id).items()
    }


def _derived_available(model: ModelConfig, availability: dict[uuid.UUID, bool]) -> bool | None:
    """派生可用性（D15③）：弃用/已禁用恒 False；否则渠道候选探测结果；未探测为 None。"""
    if model.model_base is not None and model.model_base.is_deprecated:
        return False
    if not model.is_active:
        return False
    return availability.get(model.id)


def _with_availability(
    model: ModelConfig, availability: dict[uuid.UUID, bool]
) -> model_schema.ModelConfig:
    item = wire_model_config(model)
    if item.is_deprecated or not model.is_active:
        # D15：弃用派生封禁（不依赖探测，任意租户口径恒不可用）；已禁用同口径
        item.is_available = False
    elif model.id in availability:
        item.is_available = availability[model.id]
    return item


_ABILITY_FIELDS = {
    "type",
    "provider",
    "input_modalities",
    "output_modalities",
    "features",
}


def _config_update_payload(model_data: ModelConfigUpdate, existing_model: ModelConfig) -> Dict[str, Any]:
    """更新请求 → ORM 更新 dict（type 归一 + 三新列换算，旧列停写）。

    未提交的能力维度以 `existing_model` 派生视图补齐（单字段更新不清空其余维度）；
    请求未触达能力字段时三列不重写（存量行保持原样，避免无谓写入）。
    """
    fields_set = model_data.model_fields_set
    payload = model_data.model_dump(
        exclude_unset=True,
        exclude={"input_modalities", "output_modalities", "features"},
    )
    if "type" in fields_set:
        payload["type"] = normalize_type(model_data.type)
    if fields_set & _ABILITY_FIELDS:
        payload.update(
            write_columns(
                input_modalities=model_data.input_modalities if "input_modalities" in fields_set else None,
                output_modalities=model_data.output_modalities if "output_modalities" in fields_set else None,
                features=model_data.features if "features" in fields_set else None,
                fallback_row=existing_model,
            )
        )
    return payload


def _has_custom_members(config: dict) -> bool:
    return any(
        isinstance(item, dict) and item.get("model_config_id") is not None
        for item in config.get("members") or ()
    )


def _commit_group(db: Session) -> None:
    try:
        db.commit()
    except Unavailable as exc:
        db.rollback()
        raise BusinessException("引用服务不可用，请稍后重试", BizCode.SERVICE_UNAVAILABLE) from exc
    except Rejected as exc:
        db.rollback()
        raise BusinessException("成员已变更或不满足引用要求，请刷新", BizCode.STATE_CONFLICT) from exc


class ModelConfigService:
    """模型配置服务"""

    @staticmethod
    def is_model_available(
        db: Session, model_config: ModelConfig, tenant_id: uuid.UUID | None = None
    ) -> bool | None:
        """单模型渠道可用性（详情展示）；tenant_id 缺失时返回 None（未探测）。"""
        if model_config.model_base is not None and model_config.model_base.is_deprecated:
            return False
        if not model_config.is_active:
            return False
        if tenant_id is None:
            return None
        return bool(candidate_channels_sync(db, model_config, tenant_id=tenant_id))

    @staticmethod
    def assert_refs_publishable(db: Session, config_ids: Iterable[uuid.UUID]) -> None:
        """发布门禁：引用的模型配置须处于启用且基础模型未下线状态。

        单条批量查询（无 N+1）；一次聚合抛出，已下线优先于已禁用（D15⑦ 弃用判定前置）。
        引用行不存在（已硬删/非法 id）不拦截，交由运行期报错。
        """
        ids = list(dict.fromkeys(config_ids))
        if not ids:
            return
        rows = (
            db.query(
                ModelConfig.id,
                ModelConfig.name,
                ModelConfig.is_active,
                ModelBase.is_deprecated,
            )
            .outerjoin(ModelBase, ModelBase.id == ModelConfig.model_id)
            .filter(ModelConfig.id.in_(ids))
            .all()
        )
        deprecated = [row.name for row in rows if row.is_deprecated]
        disabled = [row.name for row in rows if not row.is_active]
        if deprecated:
            raise BusinessException(
                f"以下模型已下线，请更换后再发布：{'、'.join(deprecated)}",
                BizCode.MODEL_DEPRECATED,
            )
        if disabled:
            raise BusinessException(
                f"以下模型已禁用，请更换后再发布：{'、'.join(disabled)}",
                BizCode.INVALID_PARAMETER,
            )

    @staticmethod
    def get_model_by_id(db: Session, model_id: uuid.UUID, tenant_id: uuid.UUID | None = None) -> ModelConfig:
        """运行时读数：弃用即拒（D15 读侧派生封禁）。"""
        model = ModelConfigRepository.get_by_id(db, model_id, tenant_id=tenant_id)
        if not model:
            raise BusinessException("模型配置不存在", BizCode.MODEL_NOT_FOUND)
        if model.model_base and model.model_base.is_deprecated:
            raise BusinessException(
                f"模型 '{model.name}' 已弃用，请在模型配置中更换为其他模型",
                BizCode.MODEL_DEPRECATED,
            )
        return model

    @staticmethod
    def get_model_detail(db: Session, model_id: uuid.UUID, tenant_id: uuid.UUID | None = None) -> ModelConfig:
        """管理详情读数：弃用不拦截（D15②，响应带 is_deprecated 标记，前端置灰）。"""
        model = ModelConfigRepository.get_by_id(db, model_id, tenant_id=tenant_id)
        if not model:
            raise BusinessException("模型配置不存在", BizCode.MODEL_NOT_FOUND)
        return model

    @staticmethod
    async def get_model_by_id_async(
        db: AsyncSession,
        model_id: uuid.UUID,
        tenant_id: uuid.UUID | None = None,
    ) -> ModelConfig:
        """根据ID异步获取模型配置"""
        model = await ModelConfigRepository.get_by_id_async(db, model_id, tenant_id=tenant_id)
        if not model:
            raise BusinessException("模型配置不存在", BizCode.MODEL_NOT_FOUND)
        if model.model_base and model.model_base.is_deprecated:
            raise BusinessException(
                f"模型 '{model.name}' 已弃用，请在模型配置中更换为其他模型",
                BizCode.MODEL_DEPRECATED,
            )
        return model

    @staticmethod
    async def get_runtime_model_info_async(
        db: AsyncSession,
        model_id: uuid.UUID,
        tenant_id: uuid.UUID | None = None,
    ) -> ModelInfo:
        """统一获取运行时模型信息（异步）。

        缓存只承载非密字段（model_type，300s）；凭据每次现解（spec §7：解密收敛在
        resolver 取凭据处，明文不进跨请求缓存）。旧格式（含 api_key）缓存不采信。
        """
        if tenant_id is None:
            # 无租户上下文（如变量池缺失）时显式退化为 config 自身租户，与解析层兜底语义一致
            model_row = await ModelConfigService.get_model_by_id_async(db, model_id, tenant_id=None)
            tenant_id = model_row.tenant_id
        cache_key = f"runtime_model_info:{model_id}:{tenant_id}"
        cached = await get_json_async(cache_key)
        cached_model_type: ModelType | None = None
        if (
            cached is not CACHE_MISS
            and isinstance(cached, dict)
            and "api_key" not in cached
            and isinstance(cached.get("model_type"), str)
        ):
            try:
                cached_model_type = ModelType(cached["model_type"])
            except ValueError:
                cached_model_type = None

        api_key = await ModelApiKeyService.get_available_api_key_async(
            db,
            model_id,
            tenant_id=tenant_id,
        )
        if not api_key:
            # 冷路径补全错误语义（模型不存在/已弃用/未启用/缺少凭据）
            model = await ModelConfigService.get_model_by_id_async(
                db,
                model_id,
                tenant_id=tenant_id,
            )
            if not model.is_active:
                raise BusinessException(
                    "当前模型未启用，请在模型配置中确认 API Key 和 URL 已配置后启用模型",
                    BizCode.MODEL_CONFIG_INVALID,
                )
            raise BusinessException("模型配置缺少 API Key", BizCode.INVALID_PARAMETER)

        if cached_model_type is None:
            model = await ModelConfigService.get_model_by_id_async(
                db,
                model_id,
                tenant_id=tenant_id,
            )
            cached_model_type = ModelType(model.type)
            await set_json_async(cache_key, {"model_type": cached_model_type.value}, ttl=300)

        return ModelInfo(
            model_name=api_key.model_name,
            model_type=cached_model_type,
            api_key=api_key.api_key,
            api_base=api_key.api_base,
            provider=api_key.provider,
            input_modalities=list(api_key.input_modalities or []),
            output_modalities=list(api_key.output_modalities or []),
            features=list(api_key.features or []),
            tenant_id=api_key.tenant_id,
            model_config_id=api_key.model_config_id,
            channel_id=api_key.channel_id,
            failover_plan=api_key.failover_plan,
        )

    @staticmethod
    def get_model_list(db: Session, query: ModelConfigQuery, tenant_id: uuid.UUID | None = None) -> List[model_schema.ModelConfig]:
        """获取模型配置列表（含渠道可用性：候选链非空 = True）。

        不分页，全量返回裸数组（2026-09-28 决策，与 `/models/new` 口径一致）。
        `is_available` 置位时：全量取行 → 批量探测 → 派生过滤
        （选择器隐藏已禁用/无渠道/已弃用模型，G1；租户模型量有界）。
        """
        models = ModelConfigRepository.get_list(db, query, tenant_id=tenant_id)

        availability = _probe_availability(db, models, tenant_id)
        if query.is_available is not None:
            models = [
                model
                for model in models
                if _derived_available(model, availability) is query.is_available
            ]

        return [
            _with_availability(model, availability)
            for model in models
        ]

    @staticmethod
    def get_composite_list(
        db: Session, tenant_id: uuid.UUID, search: str | None = None
    ) -> list[dict]:
        """按分组返回有序成员摘要，保留停用分组和暂不可用的成员。"""
        query = ModelConfigQuery(provider=ModelProvider.COMPOSITE, search=search)
        groups = ModelConfigRepository.get_list(db, query, tenant_id=tenant_id)
        if not groups:
            return []

        views = management_views(db, tenant_id, groups)
        return [
            {
                "id": view["id"],
                "name": view["name"],
                "type": view["type"],
                "routing_strategy": model_schema.COMPOSITE_ROUTING_STRATEGY,
                "is_active": view["is_active"],
                "is_available": view["is_available"],
                "members": view["members"],
            }
            for view in views.values()
        ]

    @staticmethod
    def get_model_list_new(db: Session, query: ModelConfigQueryNew, tenant_id: uuid.UUID | None = None) -> List[dict]:
        """获取模型配置列表（按 provider 分组，含渠道可用性）"""
        provider_groups, total = ModelConfigRepository.get_list_new(db, query, tenant_id=tenant_id)
        _ = total

        rows = [model for models in provider_groups.values() for model in models]
        if tenant_id is None:
            views = {row.id: _with_availability(row, {}).model_dump(mode="json") for row in rows}
        else:
            views = management_views(
                db, tenant_id, rows, candidates=query.is_composite is False and query.is_available is True
            )
        items = []
        for provider, models in provider_groups.items():
            visible = [
                views[model.id] for model in models
                if query.is_available is None or views[model.id]["is_available"] is query.is_available
            ]
            if visible:
                items.append({
                    "provider": provider,
                    "logo": visible[0]["logo"],
                    "tags": list(dict.fromkeys(m["type"] for m in visible)),
                    "models": visible,
                })
        return items

    @staticmethod
    def get_model_by_name(db: Session, name: str, provider: str | None = None,
                          tenant_id: uuid.UUID | None = None) -> ModelConfig:
        """根据名称获取模型配置"""
        model = ModelConfigRepository.get_by_name(db, name, provider=provider, tenant_id=tenant_id)
        if not model:
            raise BusinessException("模型配置不存在", BizCode.MODEL_NOT_FOUND)
        return model

    @staticmethod
    def search_models_by_name(db: Session, name: str, tenant_id: uuid.UUID | None = None, limit: int = 10) -> List[
        ModelConfig]:
        """按名称模糊匹配获取模型配置列表"""
        return ModelConfigRepository.search_by_name(db, name, tenant_id=tenant_id, limit=limit)

    @staticmethod
    def resolve_stored_probe_inputs(
        db: Session,
        model_config_id: uuid.UUID,
        tenant_id: uuid.UUID,
        *,
        row: ModelConfig | None = None,
        context: ProbeContext | None = None,
    ) -> Dict[str, Any]:
        """既有配置 → 探活入参（同步取数，供去重后的并发探活编排先行解析）。"""
        if row is None:
            row = _load_stored_config_row(db, model_config_id, tenant_id)
        return _resolve_stored_probe_inputs(db, row, tenant_id, context)

    @staticmethod
    async def validate_model_config(
        db: Session,
        *,
        model_name: Optional[str] = None,
        provider: Optional[str] = None,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        model_type: Optional[str] = None,
        test_message: str = "Hello",
        input_modalities: Optional[list] = None,
        output_modalities: Optional[list] = None,
        features: Optional[list] = None,
        model_config_id: Optional[uuid.UUID] = None,
        tenant_id: Optional[uuid.UUID] = None,
        client_pool: ModelClientPool | None = None,
        context: ProbeContext | None = None,
    ) -> Dict[str, Any]:
        """验证模型配置是否有效（二选一形态）

        Args:
            db: 数据库会话（候选模式不落库；config_id 模式下解析既有配置用）
            model_name: 模型名称（候选模式必填）
            provider: 提供商（候选模式必填）
            api_key: API密钥（候选模式必填）
            api_base: API基础URL
            model_type: 模型类型 (llm/embedding/rerank/image/video/asr)；
                config_id 模式缺省取配置类型，候选模式缺省 "llm"
            test_message: 测试消息
            input_modalities: 输入模态列表（契约 v2）
            output_modalities: 输出模态列表（契约 v2）
            features: 功能开关列表（契约 v2）
            model_config_id: 既有配置 ID（凭据与能力列由服务内解析）
            tenant_id: 租户 ID（config_id 模式必填，禁止隐式跨租户解析）

        Returns:
            Dict: 验证结果
        """
        if model_config_id is not None:
            row = await run_in_threadpool(_load_stored_config_row, db, model_config_id, tenant_id)
            if model_type is None:
                model_type = _enum_value(row.type)
            elif requires_bound_routing(
                str(row.provider), row.custom_channel_id, row.config
            ) and normalize_type(model_type) != normalize_type(row.type):
                raise BusinessException("模型类型与声明不一致", BizCode.INVALID_PARAMETER)
        if model_type is None:
            model_type = "llm"
        if is_asr_model(model_type):
            return {
                "valid": False,
                "message": "ASR 模型不支持配置时活体验证",
                "response": None,
                "elapsed_time": None,
                "usage": None,
                "error": "ASR 模型将在实际调用时校验模型和凭据",
                "error_type": "MediaValidationUnsupported",
            }
        if model_config_id is not None:
            stored = await run_in_threadpool(
                ModelConfigService.resolve_stored_probe_inputs,
                db, model_config_id, tenant_id, row=row, context=context,
            )
            if "probe" in stored:
                if normalize_type(model_type) != normalize_type(row.type):
                    raise BusinessException("模型类型与声明不一致", BizCode.INVALID_PARAMETER)
                await run_in_threadpool(db.rollback)
            return await ModelConfigService.validate_resolved_config(
                **stored, model_type=model_type, test_message=test_message, client_pool=client_pool
            )
        return await ModelConfigService.validate_resolved_config(
            model_name=model_name,
            provider=provider,
            api_key=api_key,
            api_base=api_base,
            model_type=model_type,
            test_message=test_message,
            input_modalities=input_modalities,
            output_modalities=output_modalities,
            features=features,
        )

    @staticmethod
    async def validate_resolved_config(
        *,
        custom_channel: ChannelSnapshot | None = None,
        is_legacy_channel: bool = False,
        probe: ProbeContext | None = None,
        config_id: uuid.UUID | None = None,
        client_pool: ModelClientPool | None = None,
        model_name: Optional[str] = None,
        provider: Optional[str] = None,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        model_type: Optional[str] = None,
        test_message: str = "Hello",
        input_modalities: Optional[list] = None,
        output_modalities: Optional[list] = None,
        features: Optional[list] = None,
    ) -> Dict[str, Any]:
        """供应商真实探活。平台配置在实际派发时按调用租户重新核验。"""
        import traceback

        model_type_lower = _enum_value(model_type)
        provider_lower = _enum_value(provider)
        is_qwen3_vl_request = provider_lower == "dashscope" and (
            (model_type_lower, model_name)
            in {
                ("embedding", "qwen3-vl-embedding"),
                ("rerank", "qwen3-vl-rerank"),
            }
        )
        try:
            start_time = time.time()

            if probe is not None:
                assert config_id is not None
                result = await probe.run(config_id, model_type_lower, test_message)
                if model_type_lower == "embedding":
                    return _embedding_result(result["vectors"], test_message, start_time)
                if model_type_lower == "rerank":
                    return _rerank_result(result["results"], test_message, start_time)
                return {
                    "valid": True,
                    "message": f"{model_type_lower.upper()} 模型配置验证成功",
                    "response": result["content"],
                    "elapsed_time": time.time() - start_time,
                    "usage": result.get("usage_metadata"),
                    "error": None,
                }

            if is_qwen3_vl_request:
                from redbear_model import is_qwen3_vl_embedding, is_qwen3_vl_reranker

                validation_input = [_enum_value(item) for item in (input_modalities or [])]
                if "text" not in validation_input:
                    validation_input.insert(0, "text")
                if "image" not in validation_input:
                    validation_input.append("image")
                shared_config = _shared_validation_config(
                    model_name=model_name,
                    provider=provider_lower,
                    api_key=api_key,
                    api_base=api_base,
                    model_type=model_type_lower,
                    input_modalities=validation_input,
                    output_modalities=output_modalities,
                    features=features,
                )
                if is_qwen3_vl_embedding(shared_config):
                    return await _validate_qwen3_vl_embedding(
                        shared_config,
                        test_message,
                        start_time,
                    )
                if is_qwen3_vl_reranker(shared_config):
                    return await _validate_qwen3_vl_rerank(shared_config, start_time)
                raise ValueError("Qwen3-VL model capability mismatch")

            shared_config = _shared_validation_config(
                model_name=model_name,
                provider=provider_lower,
                api_key=api_key,
                api_base=api_base,
                model_type=model_type_lower,
                input_modalities=input_modalities,
                output_modalities=output_modalities,
                features=features,
            )

            pool = client_pool if custom_channel is not None else None
            if is_legacy_channel:
                shared_config = shared_config.model_copy(update={"is_legacy_channel": True})
            if custom_channel is not None:
                settings = current_settings()
                shared_config = shared_config.model_copy(update={
                    "protocol": custom_channel.protocol,
                    "text_embeddings": custom_channel.text_embeddings,
                    "runtime": shared_config.runtime.model_copy(update={
                        "custom_private_targets": settings.model_custom_private_targets,
                        "embedding_batch_size": settings.embedding_batch_size,
                    }),
                })

            # 根据模型类型选择不同的验证方式（含存量 "chat" 归一口径）
            if model_type_lower in LLM_FAMILY_TYPES:
                # LLM 族模型验证 - 统一使用字符串输入
                from redbear_model.runtime import RedBearLLM

                llm = RedBearLLM(shared_config, client_pool=pool)
                try:
                    response = await llm.ainvoke(test_message)
                finally:
                    await llm.aclose()
                elapsed_time = time.time() - start_time

                content = response.content if hasattr(response, 'content') else str(response)
                usage = None
                if hasattr(response, 'usage_metadata'):
                    usage = {
                        "input_tokens": getattr(response.usage_metadata, 'input_tokens', 0),
                        "output_tokens": getattr(response.usage_metadata, 'output_tokens', 0),
                        "total_tokens": getattr(response.usage_metadata, 'total_tokens', 0)
                    }

                return {
                    "valid": True,
                    "message": f"{model_type.upper()} 模型配置验证成功",
                    "response": content,
                    "elapsed_time": elapsed_time,
                    "usage": usage,
                    "error": None
                }

            elif model_type_lower == "embedding":
                # Embedding 模型验证
                # 统一使用 RedBearEmbeddings（自动支持火山引擎多模态）
                from redbear_model.runtime import RedBearEmbeddings

                embedding = RedBearEmbeddings(shared_config, client_pool=pool)
                test_texts = [test_message] if shared_config.text_embeddings else [test_message, "测试文本"]

                try:
                    if custom_channel is not None:
                        vectors = await embedding.aembed_documents(test_texts)
                    else:
                        vectors = await asyncio.to_thread(embedding.embed_documents, test_texts)
                finally:
                    await embedding.aclose()
                if (
                    len(vectors) != len(test_texts)
                    or not vectors[0]
                    or any(len(vector) != len(vectors[0]) for vector in vectors)
                ):
                    raise RuntimeError("Embedding response does not match the request")

                return _embedding_result(vectors, test_message, start_time)

            elif model_type_lower == "rerank":
                # Rerank 模型验证（在线程中运行同步方法）
                from redbear_model.runtime import RedBearRerank

                rerank = RedBearRerank(shared_config)
                query = test_message
                documents = list(TEST_DOCUMENTS)
                try:
                    results = await asyncio.to_thread(
                        rerank.rerank, query=query, documents=documents, top_n=3
                    )
                finally:
                    await rerank.aclose()
                return _rerank_result(results, query, start_time)

            elif model_type_lower == "image":
                # 图片生成模型验证
                from redbear_model.runtime import RedBearImageGenerator

                generator = RedBearImageGenerator(shared_config)
                result = await generator.agenerate(
                    prompt="a cute panda",
                    size="2K"
                )
                elapsed_time = time.time() - start_time
                logger.info("成功生成图片，结果: %s", result)

                return {
                    "valid": True,
                    "message": "图片生成模型配置验证成功",
                    "response": f"成功生成图片，结果: {result}",
                    "elapsed_time": elapsed_time,
                    "usage": {
                        "prompt_length": len("a cute panda"),
                        "image_count": 1
                    },
                    "error": None
                }

            elif model_type_lower == "video":
                # 视频生成模型验证
                from redbear_model.runtime import RedBearVideoGenerator

                generator = RedBearVideoGenerator(shared_config)
                result = await generator.agenerate(
                    prompt="a cute panda playing in bamboo forest",
                    duration=5
                )
                elapsed_time = time.time() - start_time

                # 视频生成是异步任务，返回任务ID
                task_id = result.get("task_id") if isinstance(result, dict) else None

                return {
                    "valid": True,
                    "message": "视频生成模型配置验证成功",
                    "response": f"成功创建视频生成任务，任务ID: {task_id}",
                    "elapsed_time": elapsed_time,
                    "usage": {
                        "prompt_length": len("a cute panda playing in bamboo forest"),
                        "task_id": task_id
                    },
                    "error": None
                }

            else:
                return {
                    "valid": False,
                    "message": "不支持的模型类型",
                    "response": None,
                    "elapsed_time": None,
                    "usage": None,
                    "error": f"不支持的模型类型: {model_type}"
                }

        except Exception as e:
            # 分类匹配一律基于原始异常文本（raw）：默认展示文案恒为通用提示（不回显
            # 原文），若用覆盖后的 error_message 匹配会吞掉鉴权/连接等标记。
            raw_error_message = str(e)
            error_message = (
                "Qwen3-VL 模型验证失败"
                if is_qwen3_vl_request
                else "未知错误: 调用模型服务失败，请检查模型配置后重试"
            )
            error_type = type(e).__name__
            failure_reason: str | None = None
            # 特殊处理常见的错误类型
            if getattr(e, "code", None) == BizCode.QUOTA_EXCEEDED or _is_quota_failure(e):
                # Provider quota/arrears: keep it distinct from parameter errors so
                # the host can surface 402/3018 instead of an invalid-parameter 400.
                # Must precede the rate-limit branch: OpenAI reports quota exhaustion
                # as a RateLimitError/429 carrying the "insufficient_quota" code.
                error_message = "额度不足: 模型提供方账户额度不足或已欠费，请充值后重试"
                failure_reason = "quota_exceeded"
            elif "unsupported countries" in raw_error_message.lower() or "unsupported region" in raw_error_message.lower():
                # 区域/国家限制（适用于所有提供商）
                error_message = "区域限制: 该模型在当前区域或国家/地区不可用，请检查提供商的服务区域限制"
            elif "ValidationException" in error_type or "ValidationException" in raw_error_message:
                # 其他验证错误
                if "access denied" in raw_error_message.lower():
                    error_message = "访问被拒绝: 请检查 API 凭证和权限配置"
                else:
                    error_message = "验证失败: 请检查模型配置参数是否正确"
            elif any(
                marker in f"{error_type} {raw_error_message}".lower()
                for marker in _AUTH_ERROR_MARKERS
            ):
                error_message = "认证失败: API Key 无效或已过期"
            elif (
                "aws_access_key_id" in raw_error_message
                and "aws_secret_access_key" in raw_error_message
            ):
                # ChatBedrock/BedrockEmbeddings 构造期凭据不完整（pydantic 报错原文不可读）
                error_message = (
                    "认证失败: Bedrock 凭据不完整，API Key 需要按 "
                    "access_key_id:secret_access_key 格式填写（英文冒号分隔）"
                )
            elif (failure_kind := _connectivity_failure_kind(e)) is not None:
                if failure_kind == "read_timeout":
                    # 慢模型/上游拥塞是超时主因，不能断言地址不可达
                    error_message = (
                        f"模型响应超时: 模型在 {_validation_read_timeout():g} 秒内未返回响应"
                        f"（可能模型响应较慢或上游服务拥塞），请稍后重试"
                    )
                elif failure_kind == "interrupted":
                    error_message = (
                        "连接失败: 与模型服务的连接异常中断（网络波动或上游不稳定），"
                        "请稍后重试"
                    )
                else:
                    # 报错时必须给出实际请求地址，否则无法区分"密钥错"与"网络不通"；
                    # 按地址来源分文案：用户配置的地址 vs 官方公共端点（后者才引导配网关）
                    configured = (api_base or "").strip()
                    official = get_default_provider_api_base(provider)
                    if configured:
                        error_message = (
                            f"连接失败: 无法访问你配置的 API Base URL {configured}"
                            f"（连接超时或网络不可达），请确认该地址正确且网络可达"
                        )
                        if official and configured.rstrip("/") != official.rstrip("/"):
                            error_message += (
                                f"；如需改用官方公共端点，请清空 API Base URL（默认 {official}）"
                            )
                    else:
                        error_message = (
                            f"连接失败: 无法访问官方公共端点 {official or '默认端点'}"
                            f"（连接超时或网络不可达），请检查网络连通性，"
                            f"或为该模型配置代理/网关地址（API Base URL）"
                        )
            elif "RateLimitError" in error_type or "rate limit" in raw_error_message.lower():
                error_message = "请求频率限制: 已超过 API 调用限制"
            elif (
                "ModelNotFound" in error_type
                or "model not exist" in raw_error_message.lower()
                or "model not found" in raw_error_message.lower()
            ):
                # 首选类名（langchain_openai 对 404+模型缺失抛 OpenAIModelNotFoundError，
                # 语义信号不随上游文案漂移）；文本标记兜底其他提供商/旧式空格文案。
                # 均无法进一步区分名称错误/未开通/无权限
                error_message = "模型不存在: 请确认模型名称，或该模型未开通/不支持此接入方式"
            elif "InvalidRequestError" in error_type or "invalid request" in raw_error_message.lower():
                error_message = "无效请求: 请确认模型名称与参数是否正确"
            elif "model_copy" in raw_error_message:
                error_message = "模型消息格式错误: 请确保使用正确的模型类型（LLM/Chat）"

            # 记录详细错误日志（原始异常文本脱敏后仅落服务端日志，不回显客户端）
            logger.error("模型验证失败 - 类型: %s, 模型: %s, 提供商: %s", error_type, model_name, provider)
            logger.error("错误详情: %s", error_message)
            if custom_channel is None:
                logger.error("上游原始异常: %s", SensitiveDataFilter.filter_string(raw_error_message)[:500])
                logger.debug("完整堆栈: %s", traceback.format_exc())

            return {
                "valid": False,
                "message": f"{model_type.upper()} 模型配置验证失败",
                "response": None,
                "elapsed_time": None,
                "usage": None,
                "error": error_message,
                "error_type": error_type,
                "failure_reason": failure_reason
            }

    @staticmethod
    def _check_asr_model_name(db: Session, model_data: dict, tenant_id: uuid.UUID) -> None:
        if ModelConfigRepository.get_by_name(
            db, model_data["name"], provider=model_data["provider"], tenant_id=tenant_id,
        ):
            raise BusinessException("模型名称已存在", BizCode.DUPLICATE_NAME)

    @staticmethod
    def _save_asr_model(
        db: Session,
        model_data: dict,
        credential: dict,
        tenant_id: uuid.UUID,
        created_by: uuid.UUID | None,
    ) -> model_schema.ModelConfig:
        """ASR 落库（请求会话内单事务；失败回滚后原样上抛）。

        与宿主差异：宿主自开 ``get_db_context`` + 线程执行（旧架构无请求会话注入点），
        服务侧统一复用请求 Session，省一次连接且检查与写入同事务。
        """
        try:
            # Re-check after the probe released the read transaction: a
            # concurrent create/plaza import may have won in the meantime.
            if ModelConfigRepository.get_by_name(
                db, model_data["name"], provider=model_data["provider"], tenant_id=tenant_id,
            ):
                raise BusinessException("模型名称已存在", BizCode.DUPLICATE_NAME)
            _assert_plaza_entry_absent(
                db, name=model_data["name"], provider=model_data["provider"],
                model_type=model_data["type"],
            )
            model = ModelConfigRepository.create(db, {**model_data, "tenant_id": tenant_id})
            ChannelService(db).register_for_model(
                provider=model_data["provider"], tenant_id=tenant_id,
                model_name=model_data["name"], api_key=credential["api_key"],
                api_base=credential["api_base"], remark=credential["remark"],
                priority=credential["priority"], created_by=created_by,
            )
            db.commit()
            db.refresh(model)
            result = model_schema.ModelConfig.model_validate(model)
            cache_state = _model_option_cache_state(model)
        except Exception:
            db.rollback()
            raise
        _invalidate_model_option_states(cache_state)
        return result

    @staticmethod
    def _prepare_asr_model(
        db: Session,
        model_data: ModelConfigCreate,
        tenant_id: uuid.UUID,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """ASR 创建前置（纯 sync 零 IO）：结构校验 + 快照组装 + 同租户重名检查。"""
        credential = model_data.credential
        _require_api_base_for_local_provider(model_data.provider, credential.api_base)
        _require_wellformed_bedrock_credential(model_data.provider, credential.api_key)
        _require_wellformed_api_base(model_data.provider, credential.api_base, model_data.type)
        _require_asr_model_configuration(model_data.provider, model_data.type)
        _require_asr_api_base(credential.api_base)
        _require_supported_api_base(model_data.provider, credential.api_base, model_data.type)
        snapshot = model_data.model_dump(exclude={"credential"})
        # 三新列按 ASR 实际模态定基（audio → text；旧列 capability/is_omni 停写）
        snapshot.update(
            write_columns(
                row_type=model_data.type,
                provider=model_data.provider,
                input_modalities=model_data.input_modalities,
                output_modalities=model_data.output_modalities,
                features=model_data.features,
            )
        )
        ModelConfigService._check_asr_model_name(db, snapshot, tenant_id)
        return snapshot, credential.model_dump()

    @staticmethod
    async def create_model(
        db: Session,
        model_data: ModelConfigCreate,
        tenant_id: uuid.UUID,
        created_by: uuid.UUID | None = None,
    ) -> ModelConfig | model_schema.ModelConfig:
        """创建自定义模型：config + 点名渠道单事务落库。

        所有模型均在网络验证通过后写入：ASR 走提交探针（submit 受理即通过，
        不轮询结果）；其他模型走完整活体验证。
        """
        if model_data.provider == ModelProvider.COMPOSITE:
            raise BusinessException("请通过组合模型接口创建分组", BizCode.INVALID_PARAMETER)
        # 广场已收录（同 name/provider/type 且未下线）→ 引导走广场添加，不再落重复自定义行
        await run_in_threadpool(
            _assert_plaza_entry_absent, db, name=model_data.name, provider=model_data.provider, model_type=model_data.type
        )
        # Before any network probe: a combination with no runtime adapter can only
        # fail, and letting it reach the probe surfaced "未知错误: 调用模型服务失败".
        require_provider_supports_model_type(model_data.provider, model_data.type)
        if is_asr_model(model_data.type):
            snapshot, credential = await run_in_threadpool(
                ModelConfigService._prepare_asr_model, db, model_data, tenant_id
            )
            # End the read transaction before the probe: holding it would pin a
            # pool connection for the whole provider round-trip. The duplicate
            # check is repeated inside _save_asr_model's write transaction.
            await run_in_threadpool(db.rollback)
            await _probe_asr_submission(
                model_name=snapshot["name"],
                provider=snapshot["provider"],
                api_key=credential["api_key"],
                api_base=credential["api_base"],
                input_modalities=snapshot["input_modalities"],
                output_modalities=snapshot["output_modalities"],
                features=snapshot["features"],
            )
            return await run_in_threadpool(
                ModelConfigService._save_asr_model, db, snapshot, credential, tenant_id, created_by
            )
        # 检查名称是否已存在（同租户内；先于任何网络调用）
        if await run_in_threadpool(
            ModelConfigRepository.get_by_name, db, model_data.name,
            provider=model_data.provider, tenant_id=tenant_id,
        ):
            raise BusinessException("模型名称已存在", BizCode.DUPLICATE_NAME)

        provider = model_data.provider
        credential = model_data.credential
        _require_api_base_for_local_provider(provider, credential.api_base)
        _require_wellformed_bedrock_credential(provider, credential.api_key)
        _require_wellformed_api_base(provider, credential.api_base, model_data.type)
        _require_supported_api_base(provider, credential.api_base, model_data.type)

        # End the read transaction before the provider round-trip (see the ASR
        # branch); duplicate/plaza checks are repeated inside the write txn.
        await run_in_threadpool(db.rollback)
        validation_result = await ModelConfigService.validate_model_config(
            db=db,
            model_name=model_data.name,
            provider=provider,
            api_key=credential.api_key,
            api_base=credential.api_base,
            model_type=model_data.type,
            test_message="Hello",
            input_modalities=model_data.input_modalities,
            output_modalities=model_data.output_modalities,
            features=model_data.features,
        )
        if not validation_result["valid"]:
            raise BusinessException(
                f"模型配置验证失败: {validation_result['error']}", BizCode.INVALID_PARAMETER
            )

        return await run_in_threadpool(
            ModelConfigService._save_model, db, model_data, tenant_id, created_by
        )

    @staticmethod
    def _save_model(
        db: Session, model_data: ModelConfigCreate, tenant_id: uuid.UUID, created_by: uuid.UUID | None,
    ) -> ModelConfig:
        provider = model_data.provider
        credential = model_data.credential
        model_config_data = model_data.model_dump(
            exclude={
                "credential",
                "input_modalities",
                "output_modalities",
                "features",
            }
        )
        # 添加租户ID；type 归一（chat→llm）+ 三新列换算（旧列停写）
        model_config_data["tenant_id"] = tenant_id
        model_config_data["type"] = normalize_type(model_data.type)
        model_config_data.update(
            write_columns(
                row_type=model_data.type,
                provider=provider,
                input_modalities=model_data.input_modalities,
                output_modalities=model_data.output_modalities,
                features=model_data.features,
            )
        )

        try:
            # Re-check after the network round-trip: the read transaction was
            # released during validation, so another request may have won.
            if ModelConfigRepository.get_by_name(
                db, model_data.name, provider=provider, tenant_id=tenant_id
            ):
                raise BusinessException("模型名称已存在", BizCode.DUPLICATE_NAME)
            _assert_plaza_entry_absent(
                db, name=model_data.name, provider=provider, model_type=model_data.type
            )
            model = ModelConfigRepository.create(db, model_config_data)
            ChannelService(db).register_for_model(
                provider=provider,
                tenant_id=tenant_id,
                model_name=model_data.name,
                api_key=credential.api_key,
                api_base=credential.api_base,
                remark=credential.remark,
                priority=credential.priority,
                created_by=created_by,
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
        db.refresh(model)
        _invalidate_model_option_states(_model_option_cache_state(model))
        return model

    @staticmethod
    def get_editable_model(
        db: Session, model_id: uuid.UUID, tenant_id: uuid.UUID | None,
    ) -> ModelConfig:
        model = ModelConfigRepository.get_by_id(db, model_id, tenant_id=tenant_id)
        if model is None:
            raise BusinessException("模型配置不存在", BizCode.MODEL_NOT_FOUND)
        if model.tenant_id != tenant_id and tenant_id is not None:
            raise BusinessException("模型配置不存在", BizCode.MODEL_NOT_FOUND)
        if model.custom_channel_id is not None and not model.is_legacy_channel:
            raise BusinessException("请通过自定义连接管理模型", BizCode.FORBIDDEN)
        if model.provider == ModelProvider.COMPOSITE:
            db.refresh(model, with_for_update={"of": ModelConfig})
            if model.custom_removed_at is not None or model.tenant_id != tenant_id:
                raise BusinessException("模型配置不存在", BizCode.MODEL_NOT_FOUND)
        return model

    @staticmethod
    def check_group_references(db: Session, principal: Principal, group: ModelConfig) -> None:
        """纯平台组也可能被知识库或应用草稿使用。"""
        check_references(db, principal, [group.id])

    @staticmethod
    def update_model(db: Session, model_id: uuid.UUID, model_data: ModelConfigUpdate,
                     tenant_id: uuid.UUID | None = None) -> ModelConfig:
        """更新模型配置"""
        existing_model = ModelConfigService.get_editable_model(db, model_id, tenant_id)
        old_cache_state = _model_option_cache_state(existing_model)

        if model_data.name and model_data.name != existing_model.name:
            if ModelConfigRepository.get_by_name(db, model_data.name, provider=existing_model.provider,
                                                 tenant_id=tenant_id):
                raise BusinessException("模型名称已存在", BizCode.DUPLICATE_NAME)

        # 标识三元组（name/provider/type）变化时才校验广场收录，避免误伤存量行与
        # 广场来源行的普通编辑（改描述、切启用态等）
        fields_set = model_data.model_fields_set
        if existing_model.provider == ModelProvider.COMPOSITE and "config" in fields_set:
            raise BusinessException("请通过组合模型接口编辑成员和配置", BizCode.INVALID_PARAMETER)
        if (
            (existing_model.provider == ModelProvider.COMPOSITE or model_data.provider == ModelProvider.COMPOSITE)
            and (protected_embedding(existing_model.config) or protected_embedding(model_data.config))
            and fields_set.intersection({"config", "provider", "type", "is_public", "is_active"})
        ):
            raise BusinessException("请通过组合模型接口编辑成员和配置", BizCode.INVALID_PARAMETER)
        new_triple = (
            model_data.name if "name" in fields_set else existing_model.name,
            model_data.provider if "provider" in fields_set else existing_model.provider,
            normalize_type(model_data.type) if "type" in fields_set else existing_model.type,
        )
        # provider × type 只在组合本身变化时校验：存量非法组合（如手建的 ollama
        # rerank）改描述、改名称都不该被拦，否则这些行连改名都做不到。
        if (new_triple[1], new_triple[2]) != (existing_model.provider, existing_model.type):
            require_provider_supports_model_type(new_triple[1], new_triple[2])
        if new_triple != (existing_model.name, existing_model.provider, existing_model.type):
            _assert_plaza_entry_absent(
                db,
                name=new_triple[0],
                provider=new_triple[1],
                model_type=new_triple[2],
                source_base_id=existing_model.model_id,
            )

        model = ModelConfigRepository.update(
            db, model_id, _config_update_payload(model_data, existing_model), tenant_id=tenant_id
        )

        db.commit()
        db.refresh(model)
        invalidate_runtime_model_info(model_id)
        _invalidate_model_option_states(old_cache_state, _model_option_cache_state(model))
        return model

    @staticmethod
    def _composite_config(
        config: Dict[str, Any] | None,
        members: list[model_schema.CompositeMemberSpec],
    ) -> Dict[str, Any]:
        return {
            **(config or {}),
            "members": [m.model_dump(mode="json", exclude_none=True) for m in members],
        }

    @staticmethod
    def create_composite_model(
        db: Session, model_data: model_schema.CompositeModelCreate, tenant_id: uuid.UUID
    ) -> ModelConfig:
        """创建组合模型"""
        _reject_asr_composite(model_data.type)
        if ModelConfigRepository.get_by_name(db, model_data.name, provider=ModelProvider.COMPOSITE,
                                             tenant_id=tenant_id):
            raise BusinessException("模型名称已存在", BizCode.DUPLICATE_NAME)

        if model_data.type is None:
            raise BusinessException("请选择组合模型类型", BizCode.INVALID_PARAMETER)
        members = resolve_new_members(
            db, tenant_id, model_data.type, model_data.members, is_public=model_data.is_public,
        )

        config = ModelConfigService._composite_config(model_data.config, members)
        if model_data.type == ModelType.EMBEDDING and not model_data.is_public and (
            protected_embedding(config) or any(m.provider == ModelProvider.SPEEDBEAR for m in members)
        ):
            # 新建平台组也要记录首次建库来源，日后加入自备成员时不能反推原始服务。
            config["embedding_space_pending"] = True

        # 别名容器不虚报能力（三列固定最小集）
        model_config_data = {
            "tenant_id": tenant_id,
            "name": model_data.name,
            "type": normalize_type(model_data.type),
            "logo": model_data.logo,
            "description": model_data.description,
            "provider": ModelProvider.COMPOSITE,
            "config": config,
            "is_active": model_data.is_active,
            "is_public": model_data.is_public,
            "input_modalities": ["text"],
            "output_modalities": ["text"],
            "features": [],
        }
        if "load_balance_strategy" in model_data.model_fields_set:
            model_config_data["load_balance_strategy"] = model_data.load_balance_strategy

        model = ModelConfigRepository.create(db, model_config_data)

        _commit_group(db)
        db.refresh(model)
        _invalidate_model_option_states(_model_option_cache_state(model))
        return model

    @staticmethod
    def update_composite_model(
        db: Session, model_id: uuid.UUID, model_data: model_schema.CompositeModelCreate,
        principal: Principal,
    ) -> ModelConfig:
        """更新组合模型"""
        tenant_id = principal.tenant_id
        existing_model = ModelConfigService.get_editable_model(db, model_id, tenant_id)

        _reject_asr_composite(existing_model.type)
        if existing_model.provider != ModelProvider.COMPOSITE:
            raise BusinessException("该模型不是本租户组合模型", BizCode.INVALID_PARAMETER)

        original = existing_model.config or {}
        fields = model_data.model_fields_set
        old_cache_state = _model_option_cache_state(existing_model)
        if model_data.name != existing_model.name and ModelConfigRepository.get_by_name(
            db, model_data.name, provider=existing_model.provider, tenant_id=tenant_id
        ):
            raise BusinessException("模型名称已存在", BizCode.DUPLICATE_NAME)

        active = model_data.is_active if "is_active" in fields else existing_model.is_active
        public = model_data.is_public if "is_public" in fields else existing_model.is_public
        disabling = existing_model.is_active and not active
        if disabling or ("members" in fields and not model_data.members):
            ModelConfigService.check_group_references(db, principal, existing_model)
        if disabling and not _has_custom_members(original):
            impact = collect_model_impact(db, [model_id])
            if impact["total"]:
                raise BusinessException("组合模型仍被引用，无法停用", BizCode.RESOURCE_IN_USE)

        # 未提交成员时原样保留旧声明，包括当前失效的成员及其顺序。
        config = dict(original)
        if "config" in fields:
            config = {**(model_data.config or {}), "members": original.get("members", [])}
        if "members" in fields:
            members = resolve_new_members(
                db, tenant_id, existing_model.type, model_data.members,
                is_public=public, previous=model_schema.parse_member_specs(original),
            )
            config = ModelConfigService._composite_config(config, members)
        elif active and not existing_model.is_active and not model_schema.parse_member_specs(original):
            raise BusinessException("组合模型至少需要一个成员", BizCode.INVALID_PARAMETER)
        if public and _has_custom_members(config):
            raise BusinessException("自定义模型仅限本租户使用", BizCode.INVALID_PARAMETER)

        if "members" not in fields and "config" not in fields and public == existing_model.is_public:
            config = original
        elif existing_model.type == ModelType.EMBEDDING and (
            protected_embedding(original) or protected_embedding(config)
        ):
            if existing_model.is_public or public:
                raise BusinessException("无法核实公开组的索引来源", BizCode.RESOURCE_IN_USE)
            if "embedding_space" in original:
                config["embedding_space"] = original["embedding_space"]
                existing_model.config = config
                with db.no_autoflush:
                    if not candidate_channels_sync(db, existing_model, tenant_id):
                        raise BusinessException("无兼容的建库成员，请另建分组重建索引", BizCode.RESOURCE_IN_USE)
            elif not original.get("embedding_space_pending") and has_prior_use(tenant_id, model_id):
                raise BusinessException("旧索引缺少建库依据", BizCode.RESOURCE_IN_USE)
            elif original.get("embedding_space_pending") or protected_embedding(config):
                config["embedding_space_pending"] = True
        existing_model.config = config
        existing_model.name = model_data.name
        existing_model.is_active = active
        existing_model.is_public = public
        for field in ("logo", "description", "load_balance_strategy"):
            if field in fields:
                setattr(existing_model, field, getattr(model_data, field))

        _commit_group(db)
        db.refresh(existing_model)
        invalidate_runtime_model_info(model_id)
        _invalidate_model_option_states(
            old_cache_state,
            _model_option_cache_state(existing_model),
        )
        return existing_model

    @staticmethod
    def delete_model(
        db: Session, model_id: uuid.UUID, principal: Principal, *, composite_only: bool = False,
    ) -> bool:
        """删除模型配置（软删）；仍被业务引用时 409，清单在 ``context["impact"]``。

        组合模型同一路径；引用面见 model_impact_service（含组合被工作空间/应用引用）。
        """
        tenant_id = principal.tenant_id
        existing_model = ModelConfigService.get_editable_model(db, model_id, tenant_id)
        old_cache_state = _model_option_cache_state(existing_model)
        is_group = existing_model.provider == ModelProvider.COMPOSITE
        if composite_only and not is_group:
            raise BusinessException("该模型不是本租户组合模型", BizCode.INVALID_PARAMETER)
        if (
            existing_model.provider == ModelProvider.SPEEDBEAR
            and not existing_model.is_public
            and existing_model.model_id is not None
            and existing_model.custom_channel_id is None
        ):
            from .model_plaza_service import ModelPlazaService

            ModelPlazaService.cancel_added_model(
                db, tenant_id=tenant_id, model_config_id=model_id
            )
            invalidate_runtime_model_info(model_id)
            return True
        config = existing_model.config or {}
        if existing_model.is_legacy_channel:
            db.refresh(existing_model, with_for_update={"of": ModelConfig})
            if existing_model.tenant_id != tenant_id or existing_model.custom_removed_at is not None:
                raise BusinessException("模型配置不存在", BizCode.MODEL_NOT_FOUND)
            check_references(db, principal, [model_id])
        if is_group:
            ModelConfigService.check_group_references(db, principal, existing_model)
        if is_group and _has_custom_members(config):
            # 明确删除时释放按 ID 绑定的自备成员。停用保留全部成员以便恢复。
            remaining = [
                m for m in config["members"]
                if not (isinstance(m, dict) and m.get("model_config_id"))
            ]
            existing_model.config = {**config, "members": remaining}
        else:
            if existing_model.is_legacy_channel:
                impact = collect_model_impact(
                    db, [model_id], [(existing_model.provider, existing_model.name)], tenant_id=tenant_id
                )
            else:
                impact = collect_model_impact(db, [model_id])
            if impact["total"] > 0:
                raise BusinessException(
                    f"模型正被 {impact['total']} 处业务引用，无法删除",
                    BizCode.RESOURCE_IN_USE,
                    context={"impact": impact},
                )
        if is_group or existing_model.is_legacy_channel:
            # 显式删除后解除对手动渠道的占用，单纯停用仍保留归属。
            existing_model.custom_removed_at = utcnow_naive()
            existing_model.is_active = False
            _commit_group(db)
            success = True
        else:
            success = ModelConfigRepository.delete(db, model_id, tenant_id=tenant_id)
        invalidate_runtime_model_info(model_id)
        _invalidate_model_option_states(old_cache_state)
        return success


class ModelApiKeyService:
    """模型API Key服务（运行期壳；v2-only：恒走渠道解析）"""

    @staticmethod
    def _stamp_usage_attribution(
        api_key: RuntimeModelKey,
        tenant_id: uuid.UUID | None,
        model_config_id: uuid.UUID | str | None,
        channel_id: uuid.UUID | str | None = None,
    ) -> RuntimeModelKey:
        """在运行时 key 壳上挂用量事件归属（spec §13.2，非映射属性、不落库）。

        消费方透传给 RedBearModelConfig；tenant/config 缺失时用量事件侧跳过。
        """
        api_key.tenant_id = None if tenant_id is None else str(tenant_id)
        api_key.model_config_id = None if model_config_id is None else str(model_config_id)
        api_key.channel_id = None if channel_id is None else str(channel_id)
        return api_key

    @staticmethod
    def _runtime_api_key_from_resolved(
        resolved: ResolvedModelConfig,
        *,
        failover_plan: FailoverPlan | None = None,
    ) -> RuntimeModelKey:
        """ResolvedModelConfig → 瞬时 RuntimeModelKey 壳（不落库；id=channel_id）。

        能力载体为 profile 三列（.input_modalities/.output_modalities/.features）；
        旧列 .capability/.is_omni 为派生视图（仅冻结消费面读取，内部消费方一律读三列，
        M10 随旧列删）。

        渠道 api_base 为空（provider 级渠道）时物化 provider 公共基地址（dashscope
        原生 SDK 组合在运行期再剥离为 /api/v1），与 RedBearModelConfig 的补默认
        语义一致；本地部署 provider 无默认地址，保持空并由下游明确报错。

        failover_plan：请求内换渠道计划（spec §11.2），非映射类属瞬时挂载，
        不落库/不序列化；门面消费后自取（无 plan 时保持既有单候选行为）。
        """
        capabilities, is_omni = resolved.profile.legacy_capability_view(resolved.provider)
        key = RuntimeModelKey(
            id=resolved.channel_id,
            model_name=resolved.model_name,
            provider=str(resolved.provider),
            api_key=resolved.api_key.get_secret_value(),
            api_base=resolved.base_url
            or get_default_provider_api_base(resolved.provider, resolved.profile.type),
            capability=[str(item) for item in capabilities],
            is_omni=is_omni,
            input_modalities=[str(item) for item in resolved.profile.input_modalities],
            output_modalities=[str(item) for item in resolved.profile.output_modalities],
            features=[str(item) for item in resolved.profile.features],
        )
        key.failover_plan = failover_plan
        return ModelApiKeyService._stamp_usage_attribution(
            key, resolved.tenant_id, resolved.model_config_id, resolved.channel_id
        )

    @staticmethod
    def get_available_api_key(
        db: Session,
        model_config_id: uuid.UUID,
        tenant_id: uuid.UUID,
    ) -> Optional[RuntimeModelKey]:
        """获取可用的API Key（渠道解析；返回形状与旧路径一致）。

        tenant_id 必填：租户边界在 resolver `_validate_config_access` 校验，省略等于
        按 config 自身租户解析，禁止隐式跨租户（审计 §2.3 收紧项）。
        """
        model_config = ModelConfigRepository.get_by_id(db, model_config_id)
        if not model_config:
            return None

        if not model_config.is_active:
            return None

        try:
            if model_config.provider == ModelProvider.COMPOSITE:
                outcome = resolve_composite_plan_sync(db, model_config, tenant_id=tenant_id)
            else:
                outcome = resolve_config_plan_sync(
                    db, model_config.id, tenant_id=tenant_id, config_row=model_config
                )
        except (ModelConfigInactiveError, ModelConfigDeprecatedError):
            return None
        except SpeedbearChannelMissingError as exc:
            raise BusinessException(
                "当前租户未绑定 SpeedBear Key，请联系平台管理员初始化",
                BizCode.SPEEDBEAR_CHANNEL_MISSING,
            ) from exc
        except CredentialDecryptError as exc:
            logger.warning(
                "channel credential decrypt failed for config %s: %s",
                model_config.id,
                exc,
            )
            raise BusinessException(
                "模型渠道凭据解密失败，请前往渠道管理重新登记该 API Key",
                BizCode.CREDENTIAL_DECRYPT_ERROR,
            ) from exc
        except RedBearModelError as exc:
            logger.warning("channel resolution failed for config %s: %s", model_config.id, exc)
            return None
        if outcome is None:
            return None
        return ModelApiKeyService._runtime_api_key_from_resolved(
            outcome.resolved, failover_plan=outcome.plan
        )

    @staticmethod
    async def get_available_api_key_async(
        db: AsyncSession,
        model_config_id: uuid.UUID,
        tenant_id: uuid.UUID,
    ) -> Optional[RuntimeModelKey]:
        """Async version of get_available_api_key（tenant_id 必填，语义同 sync 版）。"""
        model_config = await ModelConfigRepository.get_by_id_async(db, model_config_id)
        if not model_config:
            return None

        if not model_config.is_active:
            return None

        try:
            if model_config.provider == ModelProvider.COMPOSITE:
                outcome = await resolve_composite_plan_async(db, model_config, tenant_id=tenant_id)
            else:
                outcome = await resolve_config_plan_async(
                    db, model_config.id, tenant_id=tenant_id, config_row=model_config
                )
        except (ModelConfigInactiveError, ModelConfigDeprecatedError):
            return None
        except SpeedbearChannelMissingError as exc:
            raise BusinessException(
                "当前租户未绑定 SpeedBear Key，请联系平台管理员初始化",
                BizCode.SPEEDBEAR_CHANNEL_MISSING,
            ) from exc
        except CredentialDecryptError as exc:
            logger.warning(
                "channel credential decrypt failed for config %s: %s",
                model_config.id,
                exc,
            )
            raise BusinessException(
                "模型渠道凭据解密失败，请前往渠道管理重新登记该 API Key",
                BizCode.CREDENTIAL_DECRYPT_ERROR,
            ) from exc
        except RedBearModelError as exc:
            logger.warning("channel resolution failed for config %s: %s", model_config.id, exc)
            return None
        if outcome is None:
            return None
        return ModelApiKeyService._runtime_api_key_from_resolved(
            outcome.resolved, failover_plan=outcome.plan
        )

    @staticmethod
    async def get_available_api_key_bridge_async(
        db: Session | AsyncSession,
        model_config_id: uuid.UUID,
        tenant_id: uuid.UUID,
    ) -> Optional[RuntimeModelKey]:
        if isinstance(db, AsyncSession):
            return await ModelApiKeyService.get_available_api_key_async(
                db,
                model_config_id,
                tenant_id=tenant_id,
            )
        return ModelApiKeyService.get_available_api_key(
            db,
            model_config_id,
            tenant_id=tenant_id,
        )


class ModelBaseService:
    """基础模型服务"""

    @staticmethod
    def get_model_base_list(db: Session, query: model_schema.ModelBaseQuery, tenant_id: uuid.UUID = None) -> List:
        models = ModelBaseRepository.get_list(db, query)

        added_ids = (
            ModelBaseRepository.get_added_model_ids(db, tenant_id, [m.id for m in models])
            if tenant_id else set()
        )

        provider_groups = {}
        for m in models:
            model_dict = wire_model_base(m).model_dump()
            if tenant_id:
                model_dict['is_added'] = m.id in added_ids

            provider = m.provider
            if provider not in provider_groups:
                provider_groups[provider] = {
                    "provider": provider,
                    "models": []
                }
            provider_groups[provider]["models"].append(model_dict)

        return list(provider_groups.values())

    @staticmethod
    def get_model_base_by_id(db: Session, model_base_id: uuid.UUID):
        model = ModelBaseRepository.get_by_id(db, model_base_id)
        if not model:
            raise BusinessException("基础模型不存在", BizCode.MODEL_NOT_FOUND)
        return model

    @staticmethod
    def create_model_base(db: Session, data: model_schema.ModelBaseCreate):
        existing = ModelBaseRepository.get_by_name_and_provider(db, data.name, data.provider)
        if existing:
            raise BusinessException("模型已存在", BizCode.DUPLICATE_NAME)
        # Same gate as the custom-model path: a plaza entry with no runtime adapter
        # would be addable here and only fail later at invoke time.
        require_provider_supports_model_type(data.provider, data.type)
        create_data = data.model_dump(
            exclude={"input_modalities", "output_modalities", "features"}
        )
        create_data["type"] = normalize_type(data.type)
        create_data.update(
            write_columns(
                row_type=data.type,
                provider=data.provider,
                input_modalities=data.input_modalities,
                output_modalities=data.output_modalities,
                features=data.features,
            )
        )
        model_base = ModelBaseRepository.create(db, create_data)
        db.commit()
        db.refresh(model_base)
        return model_base

    @staticmethod
    def update_model_base(db: Session, model_base_id: uuid.UUID, data: model_schema.ModelBaseUpdate):
        raw = data.model_dump(exclude_unset=True)
        fields_set = set(raw.keys())
        payload = {key: value for key, value in raw.items() if key not in _ABILITY_FIELDS}
        if "type" in fields_set:
            payload["type"] = normalize_type(raw["type"])
        if fields_set & _ABILITY_FIELDS:
            existing = ModelBaseRepository.get_by_id(db, model_base_id)
            if not existing:
                raise BusinessException("基础模型不存在", BizCode.MODEL_NOT_FOUND)
            payload.update(
                write_columns(
                    input_modalities=raw.get("input_modalities") if "input_modalities" in fields_set else None,
                    output_modalities=raw.get("output_modalities") if "output_modalities" in fields_set else None,
                    features=raw.get("features") if "features" in fields_set else None,
                    fallback_row=existing,
                )
            )
        model_base = ModelBaseRepository.update(db, model_base_id, payload)
        if not model_base:
            raise BusinessException("基础模型不存在", BizCode.MODEL_NOT_FOUND)
        db.commit()
        db.refresh(model_base)
        if "is_deprecated" in payload:
            _invalidate_model_base_caches(_model_base_configs(db, model_base_id))
        return model_base

    @staticmethod
    def delete_model_base(db: Session, model_base_id: uuid.UUID) -> dict:
        """软停用基础模型（is_deprecated=True，配置与历史引用保留，运行期报 MODEL_DEPRECATED）。

        返回全量引用面清单（跨租户聚合；停用不阻塞，由调用方透出影响面）。
        """
        model_base = ModelBaseRepository.get_by_id(db, model_base_id)
        if not model_base:
            raise BusinessException("基础模型不存在", BizCode.MODEL_NOT_FOUND)
        configs = _model_base_configs(db, model_base_id)
        impact = collect_model_impact(
            db,
            [config.id for config in configs],
            base_pairs={(model_base.provider, model_base.name)},
        )
        ModelBaseRepository.update(db, model_base_id, {"is_deprecated": True})
        db.commit()
        _invalidate_model_base_caches(configs)
        return impact

    @staticmethod
    def add_model_from_plaza(
        db: Session, model_base_id: uuid.UUID, tenant_id: uuid.UUID,
        connection_id: uuid.UUID | None = None,
    ) -> ModelConfig:
        """未选择专用连接时保留旧广场入口和原有维护限制。"""
        model_base = db.get(ModelBase, model_base_id, with_for_update=True, populate_existing=True)
        if not model_base:
            raise BusinessException("基础模型不存在", BizCode.MODEL_NOT_FOUND)

        if model_base.is_deprecated:
            raise BusinessException(
                f"模型 '{model_base.name}' 已下线，请选择其他模型",
                BizCode.MODEL_DEPRECATED,
            )
        if (
            getattr(model_base, "upstream_catalog_id", None) is not None
            and getattr(model_base, "listing_status", "not_listed") != "listed"
        ):
            raise BusinessException("模型未上架，不能添加", BizCode.STATE_CONFLICT)

        if ModelBaseRepository.check_added_by_tenant(db, model_base_id, tenant_id):
            raise BusinessException("模型已添加", BizCode.DUPLICATE_NAME)

        require_provider_supports_model_type(model_base.provider, model_base.type)
        model_config_data = {
            "model_id": model_base_id,
            "tenant_id": tenant_id,
            "name": model_base.name,
            "provider": model_base.provider,
            "type": normalize_type(model_base.type),
            "logo": model_base.logo,
            "description": model_base.description,
            "is_active": True,
        }
        # 三新列从 base 复制（base 新列空则旧列派生；旧列停写）
        model_config_data.update(
            write_columns(
                row_type=model_base.type,
                provider=model_base.provider,
                fallback_row=model_base,
            )
        )
        model_config = ModelConfigRepository.create(db, model_config_data)
        if connection_id is not None:
            with db.no_autoflush:
                bind_catalog_model(db, model_config, connection_id)
        ModelBaseRepository.increment_add_count(db, model_base_id)
        db.commit()
        db.refresh(model_config)
        if connection_id is not None:
            notify_channel_change(tenant_id, model_config.provider)
            invalidate_workspace_model_options([tenant_id])
        return model_config


__all__ = [
    "ModelApiKeyService",
    "ModelBaseService",
    "ModelConfigService",
    "is_asr_model",
]
