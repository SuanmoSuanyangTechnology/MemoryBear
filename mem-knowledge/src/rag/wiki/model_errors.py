"""Wiki 调用重试策略。保留知识库业务码，仅在本轮诊断中细分原因。"""

from error_core.codes import BizCode, coerce_code
from redbear_model import ModelConfigDeprecatedError

from ...integrations.model.errors import (
    ModelInvokeConfigurationError,
    ModelInvokeFailedError,
    ModelInvokeTimeoutError,
    ModelInvokeUnavailableError,
)
from ...utils.progress_errors import model_advice
from .config import WikiError


def _model_failure(exc: Exception) -> tuple[str, bool] | None:
    if isinstance(exc, ModelInvokeTimeoutError):
        return "timeout", True
    if isinstance(exc, ModelInvokeUnavailableError):
        return "unavailable", True
    if isinstance(exc, (ModelInvokeConfigurationError, ModelConfigDeprecatedError)):
        return "configuration", False
    if not isinstance(exc, ModelInvokeFailedError):
        return None

    # 先看具体业务码，额度耗尽也可能使用 HTTP 429。
    raw = exc.remote_code
    code = coerce_code(raw) if isinstance(raw, int) or (
        isinstance(raw, str) and raw.isascii() and len(raw) < 80
    ) else None
    if code in {
        BizCode.API_KEY_QPS_LIMIT_EXCEEDED, BizCode.API_KEY_RATE_LIMIT_EXCEEDED,
        BizCode.RATE_LIMITED, BizCode.RATE_LIMIT_EXCEEDED,
    }:
        return "rate_limit", exc.retryable
    if model_advice(code=code) or exc.http_status in {401, 402, 403}:
        return "model_advice", False
    if code == BizCode.INVALID_PARAMETER or exc.http_status == 400:
        if "range of max_tokens should be" in exc.message.lower():
            return "output_limit", False
        return "parameters", False
    if exc.http_status == 429:
        return "rate_limit", exc.retryable
    # gRPC 的错误帧没有 HTTP 状态，10003 也可能是普通服务异常。
    if exc.http_status == 504 or (
        code == BizCode.SERVICE_UNAVAILABLE
        and exc.message.startswith(("流式响应空闲超时（", "首帧超时（"))
    ):
        return "timeout", True
    if code == BizCode.SERVICE_UNAVAILABLE or exc.http_status in {502, 503}:
        return "unavailable", exc.retryable
    return None


def model_error(exc: Exception, details: dict) -> WikiError:
    from ...errors.mapping import map_model_error

    mapped = map_model_error(exc)
    retryable = mapped.retryable
    if failure := _model_failure(exc):
        reason, retryable = failure
        details["model_failure"] = reason
        if isinstance(exc, ModelInvokeFailedError):
            details["remote_code"] = exc.remote_code
            details["http_status"] = exc.http_status
    return WikiError(mapped.code, retryable=retryable, diagnostics=details)
