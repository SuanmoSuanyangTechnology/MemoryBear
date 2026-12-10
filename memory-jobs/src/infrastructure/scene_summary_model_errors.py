"""Transport-neutral model service client errors."""

from __future__ import annotations

import logging
from uuid import UUID

from error_core.codes import BizCode, code_name, coerce_code
from redbear_model.errors import (
    RemoteInvokeError,
    RemoteInvokeFailedError,
    RemoteInvokeIdleTimeoutError,
    RemoteInvokeProtocolError,
)

logger = logging.getLogger(__name__)


class ModelServiceClientError(Exception):
    """Base class for model service integration failures."""


class ModelServiceUnavailableError(ModelServiceClientError):
    """The model service could not be reached."""


class ModelServiceTimeoutError(ModelServiceClientError):
    """The model service did not respond before the configured timeout."""


class ModelServiceConfigurationError(ModelServiceClientError):
    """The model service integration configuration is invalid."""


class ModelServiceProtocolError(ModelServiceClientError):
    """The model service violated the response contract (malformed or truncated stream)."""


class ModelInvokeFailedError(ModelServiceClientError):
    """The model service ran the invoke and reported a terminal failure.

    ``biz_code`` 由服务侧码面翻译而来（SSE 帧给 ``BizCode`` 名、JSON 信封给数值），
    语义**透传不重编码**（设计 §2.4）：已知码取宿主枚举值，未知数值码原样保留；
    调用方按保留后的码值经既有 ``HTTP_MAPPING`` 决定对外状态。
    """

    def __init__(
        self,
        *,
        biz_code: BizCode | int,
        message: str,
        user_msg: str | None = None,
        detail: str | None = None,
        attempts: int | None = None,
        channel_id: UUID | None = None,
        retryable: bool = False,
        http_status: int | None = None,
    ):
        self.biz_code = biz_code
        self.user_msg = user_msg
        self.detail = detail if detail is not None else message
        # ``message`` is a compatibility alias of the diagnostic surface,
        # matching ``RemoteInvokeFailedError`` in the model package.
        self.message = self.detail
        self.attempts = attempts
        self.channel_id = channel_id
        self.retryable = retryable
        self.http_status = http_status
        super().__init__(f"Model invoke failed ({code_name(biz_code)}): {self.detail}")


def biz_code_from_remote(code: str | int | None) -> BizCode | int:
    """服务侧码面 → 宿主码：已知值归一为枚举成员，未知数值码原样保留。

    两枚举的模型域取值逐项对齐（服务侧 ``src/errors.py`` 是宿主的按位移植），已知
    名字与数字串经 ``error_core`` 归一到宿主枚举；未知数值码不得塌缩——按「未知码
    保真」口径直接透传，未知名字记警告后归 ``UPSTREAM_UNKNOWN``。
    """

    numeric = coerce_code(code)
    if numeric is None and isinstance(code, str):
        # SSE frames carry the service-side enum name in lower case.
        numeric = coerce_code(code.strip().upper())
    if numeric is None:
        logger.warning("model_service_invoke_unknown_code code=%r", code)
        return int(BizCode.UPSTREAM_UNKNOWN)
    try:
        return BizCode(numeric)
    except ValueError:
        return numeric


def to_host_error(exc: RemoteInvokeError) -> ModelServiceClientError:
    """包内错误 → 宿主错误语汇（唯一翻译点；码面透传不重编码）。"""

    if isinstance(exc, RemoteInvokeIdleTimeoutError):
        error: ModelServiceClientError = ModelServiceTimeoutError(
            f"Model invoke produced no frame within {exc.idle_seconds:g}s"
        )
    elif isinstance(exc, RemoteInvokeProtocolError):
        error = ModelServiceProtocolError(str(exc))
    elif isinstance(exc, RemoteInvokeFailedError):
        error = ModelInvokeFailedError(
            biz_code=biz_code_from_remote(exc.code),
            message=exc.detail,
            user_msg=exc.msg,
            detail=exc.detail,
            attempts=exc.attempts,
            channel_id=exc.channel_id,
            retryable=exc.retryable,
            http_status=exc.http_status,
        )
    else:
        error = ModelServiceUnavailableError("Model service is unavailable")
    logger.warning(
        "model_invoke_failed error=%s remote=%s detail=%s",
        type(error).__name__,
        type(exc).__name__,
        exc,
    )
    return error
