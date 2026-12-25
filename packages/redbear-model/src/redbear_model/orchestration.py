"""请求内换渠道编排（spec §11.2）。

沿 resolver 有序候选链执行单次调用：瞬时网络（connection/timeout）同渠道重试、
可换渠道错误（429/鉴权失败/5xx/凭据解密失败）顺延下一候选、400 类业务错误与
不可分类异常原样透传、候选耗尽聚合报错。usage 事件发布不在此模块（宿主从
`FallbackOutcome` 派生 attempts/fallback 归因）。

宿主门面走 pair 入口：`FailoverPlan`（入口快照 + 密文候选链）→ `run_failover_plan`；
单 config + 渠道链形状保留为兼容口（`run_with_channel_fallback`，membranes 组合编排
成员传 `model_name` 锚点）。流式走 `run_failover_plan_stream{,_async}`：invoke 返回
惰性迭代器，本模块在候选循环内 eager 拉首块——首块前失败照常换渠道/同渠道重试，
首块产出即锁定（其后失败由消费方透传为终态）。

``on_candidate_failure`` 为观测面回调（放弃决策点：解密失败/瞬时重试耗尽/可换渠道），
默认 None 零行为变化；回调异常吞掉，不干扰编排主流程。
"""

from __future__ import annotations

import itertools
import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Generic, TypeVar
from uuid import UUID

from error_core.codes import BizCode
from error_core.supplier import ChannelFailure

from .contracts import ChannelSnapshot, ModelConfigSnapshot, ResolvedModelConfig
from .crypto import CredentialCipher
from .errors import (
    ChannelSwitchExhaustedError,
    CredentialDecryptError,
    NoAvailableChannelError,
)
from .providers.error_catalog import (
    classify_provider_failure,
    is_client_disconnect,
    to_channel_failure,
)
from .resolver import build_resolved_from_channel

R = TypeVar("R")

logger = logging.getLogger(__name__)

_TRANSIENT_NAME_TOKENS = (
    "connection",
    "connect",
    "timeout",
    "reset",
    "unreachable",
    "networkerror",
)


def _causes(exc: BaseException):
    """沿 __cause__/__context__ 链遍历（含头部，去重，深度上限 8）。"""
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    for _ in range(8):
        if not pending:
            return
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        for wrapped in (current.__cause__, current.__context__):
            if isinstance(wrapped, BaseException):
                pending.append(wrapped)


def _http_status(exc: BaseException) -> int | None:
    for current in _causes(exc):
        status = getattr(current, "status_code", None)
        if status is None:
            response = getattr(current, "response", None)
            if isinstance(response, dict):
                status = response.get("status_code")
            else:
                status = getattr(response, "status_code", None)
        try:
            if status is not None:
                return int(status)
        except (TypeError, ValueError):
            continue
    return None


#: 纯三位数字是 HTTP 状态回显（SpeedBear 402 的 ``error.code`` 固定为 "402"），
#: 不能当分级码用；真正的分级在 ``error.error_code``。
_STATUS_ECHO = re.compile(r"\d{3}")


def _str_attr(exc: BaseException, name: str) -> str | None:
    value = getattr(exc, name, None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _error_code_in_body(body: object) -> str | None:
    """读响应体里的 ``error.error_code``（SpeedBear 402 分级的唯一机器字段）。

    OpenAI 兼容 SDK 会把 ``body["error"]`` 剥壳后挂到 ``exc.body``；直接透传的宿主
    也可能保留 ``{"error": {...}}`` 外壳，两种形态都读。非 JSON / 非映射静默跳过。
    """

    if isinstance(body, bytes):
        body = body.decode("utf-8", "ignore")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (TypeError, ValueError):
            return None
    if not isinstance(body, Mapping):
        return None
    for container in (body.get("error"), body):
        if not isinstance(container, Mapping):
            continue
        value = container.get("error_code")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def upstream_error_code(exc: BaseException) -> str | None:
    """沿异常链读取供应商错误码（字符串），供逐供应商映射使用。

    顺序：``error_code`` 属性 → 响应体 ``error.error_code`` → ``code``（跳过纯三位
    HTTP 状态回显）→ ``type``。既有供应商把码挂在异常属性 ``code`` 上，SpeedBear
    1.13 起只把分级码放在响应体内，故响应体必须先于 ``code`` 读。
    """

    for current in _causes(exc):
        if value := _str_attr(current, "error_code"):
            return value
        if value := _error_code_in_body(getattr(current, "body", None)):
            return value
        value = _str_attr(current, "code")
        if value and not _STATUS_ECHO.fullmatch(value):
            return value
        if value := _str_attr(current, "type"):
            return value
    return None


def is_transient_channel_error(exc: BaseException) -> bool:
    """瞬时网络（connection/timeout/连接重置，spec §11.2 首行）→ 同渠道重试。

    整条异常链带明确 HTTP 状态码的失败不属瞬时网络（429/5xx 走 switchable 判定），
    避免两谓词对同一异常误判错序。
    """
    if _http_status(exc) is not None:
        return False
    for current in _causes(exc):
        if isinstance(current, (TimeoutError, ConnectionError)):
            return True
        name = type(current).__name__.lower()
        if any(token in name for token in _TRANSIENT_NAME_TOKENS):
            return True
    return False


#: 402 里只有渠道级额度不足可换渠道：租户/项目/Key 级额度不足换渠道也不会有额度，
#: 换过去只会把一次可解释的失败变成一次无谓的上游调用。
_SWITCHABLE_QUOTA_PREFIXES = ("BILLING_CHANNEL_", "ENDPOINT_NO_CHANNEL_QUOTA")


def _is_channel_quota_error(upstream_code: str | None) -> bool:
    normalized = (upstream_code or "").upper()
    return any(normalized.startswith(prefix) for prefix in _SWITCHABLE_QUOTA_PREFIXES)


def is_switchable_channel_error(
    exc: BaseException, *, upstream_code: str | None = None
) -> bool:
    """可换渠道（429/5xx/鉴权失败/凭据无效/渠道级额度不足，spec §11.2）→ 顺延下一候选。"""
    for current in _causes(exc):
        if isinstance(current, CredentialDecryptError):
            return True
    status = _http_status(exc)
    if status == 402:
        # 只有渠道级额度不足（上游声明会话内可能恢复）才值得换渠道。
        return _is_channel_quota_error(
            upstream_code if upstream_code is not None else upstream_error_code(exc)
        )
    return status is not None and (status in (401, 403, 429) or status >= 500)


def is_terminal_channel_error(exc: BaseException) -> bool:
    """不可重试（400 类业务错误：内容审查/上下文超长/模型不存在）→ 直接透传。"""
    status = _http_status(exc)
    return (
        status is not None
        and 400 <= status < 500
        and status not in (401, 403, 429)
    )


@dataclass(frozen=True)
class FailoverCandidate:
    """候选对：模型 config 快照 + 命中渠道。anchor = model_name or config.name（调用锚点名）。"""

    config: ModelConfigSnapshot
    channel: ChannelSnapshot
    model_name: str | None = None

    @property
    def anchor(self) -> str:
        return self.model_name or self.config.name


@dataclass(frozen=True)
class FailoverPlan:
    """请求内换渠道计划：入口快照 + 密文候选链（零明文、零 cipher、零 Session）。

    宿主解析面构建（复合链切片后 candidates[0] 恒为壳渠道），门面消费时注入 cipher 执行。
    空链/耗尽的错误身份取 entry（复合传组合 config）。
    """

    entry: ModelConfigSnapshot
    tenant_id: UUID
    candidates: tuple[FailoverCandidate, ...]


@dataclass(frozen=True)
class FallbackOutcome(Generic[R]):
    """编排成功结果与归因：attempts = invoke 调用次数，switched = 胜出候选非首个被尝试者。"""

    result: R
    resolved: ResolvedModelConfig
    attempts: int
    switched: bool
    failures: tuple[ChannelFailure, ...]


def _notify_candidate_failure(
    hook: Callable[[FailoverCandidate, BaseException], None] | None,
    candidate: FailoverCandidate,
    exc: BaseException,
) -> None:
    """观测面回调：仅在「放弃该候选」决策点触发；回调异常吞掉（不动主流程）。"""
    if hook is None:
        return
    try:
        hook(candidate, exc)
    except Exception:
        logger.warning(
            "on_candidate_failure hook raised for channel %s",
            candidate.channel.id,
            exc_info=True,
        )


def _channel_failure(
    candidate: FailoverCandidate, exc: BaseException
) -> ChannelFailure:
    """放弃候选时固化归因：按渠道供应商目录分类，凭据解密失败保留自身语义。"""

    if isinstance(exc, CredentialDecryptError):
        return ChannelFailure(
            channel_id=candidate.channel.id,
            provider=candidate.channel.provider,
            error_type=type(exc).__name__,
            biz_code=int(BizCode.CREDENTIAL_DECRYPT_ERROR),
            http_status=None,
            upstream_code=None,
            message=str(exc),
            retryable=False,
        )
    return to_channel_failure(
        classify_provider_failure(
            candidate.channel.provider,
            _http_status(exc),
            upstream_error_code(exc),
            str(exc),
            channel_id=candidate.channel.id,
        ),
        type(exc).__name__,
    )


def run_candidate_fallback(
    candidates: Sequence[FailoverCandidate],
    *,
    entry: ModelConfigSnapshot,
    tenant_id: UUID,
    cipher: CredentialCipher,
    invoke: Callable[[ResolvedModelConfig], R],
    is_candidate_available: Callable[[FailoverCandidate], bool] | None = None,
    max_attempts_per_channel: int = 3,
    on_candidate_failure: Callable[[FailoverCandidate, BaseException], None]
    | None = None,
) -> FallbackOutcome[R]:
    """§11.2 非流式 pair 编排：沿候选链执行，返回首个成功结果与归因。

    与 run_with_channel_fallback 同语义，差异是候选各带自己的 config（复合链成员异构）。
    瞬时网络错误同候选重试（至多 max_attempts_per_channel 次 = 1 首发 + 2 重试），
    可换渠道错误顺延下一候选，terminal/不可分类原样透传；全耗尽 →
    ChannelSwitchExhaustedError。空链/全被过滤 → NoAvailableChannelError（用 entry 身份）。
    attempts 计 invoke 次数（解密失败不占），switched 指同渠道瞬时重试之外的换渠道。
    """
    available = (
        is_candidate_available
        if is_candidate_available is not None
        else (lambda _candidate: True)
    )
    failures: list[ChannelFailure] = []
    last_error: BaseException | None = None
    attempted = False
    attempts = 0
    first_attempted: int | None = None
    for index, candidate in enumerate(candidates):
        if not available(candidate):
            continue
        attempted = True
        if first_attempted is None:
            first_attempted = index
        for attempt in range(max_attempts_per_channel):
            try:
                resolved = build_resolved_from_channel(
                    candidate.config,
                    candidate.channel,
                    tenant_id=tenant_id,
                    model_name=candidate.anchor,
                    cipher=cipher,
                )
                attempts += 1
                result = invoke(resolved)
                return FallbackOutcome(
                    result=result,
                    resolved=resolved,
                    attempts=attempts,
                    switched=index != first_attempted,
                    failures=tuple(failures),
                )
            except CredentialDecryptError as exc:  # 凭据无效：立即顺延，不占瞬时重试预算
                last_error = exc
                failures.append(_channel_failure(candidate, exc))
                _notify_candidate_failure(on_candidate_failure, candidate, exc)
                break
            except Exception as exc:
                last_error = exc
                if is_client_disconnect(_http_status(exc), upstream_error_code(exc)):
                    raise  # 调用方已断开：不重试、不换渠道
                if is_transient_channel_error(exc):
                    if attempt < max_attempts_per_channel - 1:
                        continue
                    failures.append(_channel_failure(candidate, exc))
                    _notify_candidate_failure(on_candidate_failure, candidate, exc)
                    break
                if is_switchable_channel_error(exc, upstream_code=upstream_error_code(exc)):
                    failures.append(_channel_failure(candidate, exc))
                    _notify_candidate_failure(on_candidate_failure, candidate, exc)
                    break
                raise  # terminal 或不可分类：原样透传
    if not attempted:
        raise NoAvailableChannelError(
            entry.model_config_id,
            entry.provider.value,
            entry.name,
            "empty channel chain or all filtered by cooldown",
        )
    raise ChannelSwitchExhaustedError(
        entry.model_config_id,
        entry.provider.value,
        entry.name,
        failures,
        last_error,
    )


async def run_candidate_fallback_async(
    candidates: Sequence[FailoverCandidate],
    *,
    entry: ModelConfigSnapshot,
    tenant_id: UUID,
    cipher: CredentialCipher,
    invoke: Callable[[ResolvedModelConfig], Awaitable[R]],
    is_candidate_available: Callable[[FailoverCandidate], bool] | None = None,
    max_attempts_per_channel: int = 3,
    before_attempt: Callable[[], Awaitable[object]] | None = None,
    on_candidate_failure: Callable[[FailoverCandidate, BaseException], None]
    | None = None,
) -> FallbackOutcome[R]:
    """run_candidate_fallback 的 async 态（异步宿主运行解析面，GC#11）。"""
    available = (
        is_candidate_available
        if is_candidate_available is not None
        else (lambda _candidate: True)
    )
    failures: list[ChannelFailure] = []
    last_error: BaseException | None = None
    attempted = False
    attempts = 0
    first_attempted: int | None = None
    for index, candidate in enumerate(candidates):
        if not available(candidate):
            continue
        attempted = True
        if first_attempted is None:
            first_attempted = index
        for attempt in range(max_attempts_per_channel):
            # 本地授权失败不参与供应商网络故障的重试、切换和冷却分类。
            if before_attempt is not None:
                await before_attempt()
            try:
                resolved = build_resolved_from_channel(
                    candidate.config,
                    candidate.channel,
                    tenant_id=tenant_id,
                    model_name=candidate.anchor,
                    cipher=cipher,
                )
                attempts += 1
                result = await invoke(resolved)
                return FallbackOutcome(
                    result=result,
                    resolved=resolved,
                    attempts=attempts,
                    switched=index != first_attempted,
                    failures=tuple(failures),
                )
            except CredentialDecryptError as exc:
                last_error = exc
                failures.append(_channel_failure(candidate, exc))
                _notify_candidate_failure(on_candidate_failure, candidate, exc)
                break
            except Exception as exc:
                last_error = exc
                if is_client_disconnect(_http_status(exc), upstream_error_code(exc)):
                    raise  # 调用方已断开：不重试、不换渠道
                if is_transient_channel_error(exc):
                    if attempt < max_attempts_per_channel - 1:
                        continue
                    failures.append(_channel_failure(candidate, exc))
                    _notify_candidate_failure(on_candidate_failure, candidate, exc)
                    break
                if is_switchable_channel_error(exc, upstream_code=upstream_error_code(exc)):
                    failures.append(_channel_failure(candidate, exc))
                    _notify_candidate_failure(on_candidate_failure, candidate, exc)
                    break
                raise
    if not attempted:
        raise NoAvailableChannelError(
            entry.model_config_id,
            entry.provider.value,
            entry.name,
            "empty channel chain or all filtered by cooldown",
        )
    raise ChannelSwitchExhaustedError(
        entry.model_config_id,
        entry.provider.value,
        entry.name,
        failures,
        last_error,
    )


def run_failover_plan(
    plan: FailoverPlan,
    *,
    cipher: CredentialCipher,
    invoke: Callable[[ResolvedModelConfig], R],
    is_candidate_available: Callable[[FailoverCandidate], bool] | None = None,
    max_attempts_per_channel: int = 3,
    on_candidate_failure: Callable[[FailoverCandidate, BaseException], None]
    | None = None,
) -> FallbackOutcome[R]:
    """宿主门面入口：FailoverPlan → 编排（cipher 由消费方注入，plan 本身上下文无关）。"""
    return run_candidate_fallback(
        plan.candidates,
        entry=plan.entry,
        tenant_id=plan.tenant_id,
        cipher=cipher,
        invoke=invoke,
        is_candidate_available=is_candidate_available,
        max_attempts_per_channel=max_attempts_per_channel,
        on_candidate_failure=on_candidate_failure,
    )


async def run_failover_plan_async(
    plan: FailoverPlan,
    *,
    cipher: CredentialCipher,
    invoke: Callable[[ResolvedModelConfig], Awaitable[R]],
    is_candidate_available: Callable[[FailoverCandidate], bool] | None = None,
    max_attempts_per_channel: int = 3,
    on_candidate_failure: Callable[[FailoverCandidate, BaseException], None]
    | None = None,
) -> FallbackOutcome[R]:
    """run_failover_plan 的 async 态。"""
    return await run_candidate_fallback_async(
        plan.candidates,
        entry=plan.entry,
        tenant_id=plan.tenant_id,
        cipher=cipher,
        invoke=invoke,
        is_candidate_available=is_candidate_available,
        max_attempts_per_channel=max_attempts_per_channel,
        on_candidate_failure=on_candidate_failure,
    )


def open_stream(call: Callable[[], Iterator[R]]) -> Iterator[R]:
    """打开候选流并 eager 拉首块：产出前失败留在编排内（可换渠道），空流 → 空迭代器。

    首块产出后不再由编排接管：其后失败对消费方是终态错误，不换候选（避免重复输出）。
    """
    iterator = iter(call())
    try:
        first = next(iterator)
    except StopIteration:
        return iter(())
    return itertools.chain((first,), iterator)


async def open_astream(call: Callable[[], AsyncIterator[R]]) -> AsyncIterator[R]:
    """open_stream 的 async 态：**必须 await**（await 时完成首块拉取），返回值才是异步迭代器。

    刻意不写成异步生成器（`async def ... yield`）——那会把首块拉取推迟到消费方首次
    `__anext__`，落在候选循环之外，换渠道与同渠道重试全部失效。
    """
    iterator = call().__aiter__()
    try:
        first = await iterator.__anext__()
    except StopAsyncIteration:
        return _empty_astream()
    return _chained_astream(first, iterator)


async def _chained_astream(first: R, rest: AsyncIterator[R]) -> AsyncIterator[R]:
    yield first
    async for chunk in rest:
        yield chunk


async def _empty_astream() -> AsyncIterator[R]:
    return
    yield  # pragma: no cover - 使函数成为空异步生成器


def run_failover_plan_stream(
    plan: FailoverPlan,
    *,
    cipher: CredentialCipher,
    invoke: Callable[[ResolvedModelConfig], Iterator[R]],
    is_candidate_available: Callable[[FailoverCandidate], bool] | None = None,
    max_attempts_per_channel: int = 3,
    on_candidate_failure: Callable[[FailoverCandidate, BaseException], None]
    | None = None,
) -> FallbackOutcome[Iterator[R]]:
    """run_failover_plan 的流式形态：invoke 返回惰性迭代器，本入口在候选循环内 eager 拉首块。

    首块前失败（含 call() 自身抛错）走与非流式完全相同的归类：瞬时网络 → 同候选重试、
    可换渠道/解密失败 → 顺延下一候选、terminal/不可分类 → 原样透传。首块产出后本编排
    交棒。attempts/switched/resolved/failures 归因与非流式逐字段一致。
    """
    return run_failover_plan(
        plan,
        cipher=cipher,
        invoke=lambda resolved: open_stream(lambda: invoke(resolved)),
        is_candidate_available=is_candidate_available,
        max_attempts_per_channel=max_attempts_per_channel,
        on_candidate_failure=on_candidate_failure,
    )


async def run_failover_plan_stream_async(
    plan: FailoverPlan,
    *,
    cipher: CredentialCipher,
    invoke: Callable[[ResolvedModelConfig], AsyncIterator[R]],
    is_candidate_available: Callable[[FailoverCandidate], bool] | None = None,
    max_attempts_per_channel: int = 3,
    on_candidate_failure: Callable[[FailoverCandidate, BaseException], None]
    | None = None,
) -> FallbackOutcome[AsyncIterator[R]]:
    """run_failover_plan_stream 的 async 态（候选循环的 await 内完成首块拉取）。

    invoke 为普通可调用、返回惰性异步迭代器（两形态一致）。勿写成 `async def`：协程
    没有 `__aiter__`，会在拉首块处直接 AttributeError——需要惰性求值而非先建后传。
    """
    return await run_failover_plan_async(
        plan,
        cipher=cipher,
        invoke=lambda resolved: open_astream(lambda: invoke(resolved)),
        is_candidate_available=is_candidate_available,
        max_attempts_per_channel=max_attempts_per_channel,
        on_candidate_failure=on_candidate_failure,
    )


def run_with_channel_fallback(
    config: ModelConfigSnapshot,
    ordered_channels: list[ChannelSnapshot],
    *,
    tenant_id: UUID,
    cipher: CredentialCipher,
    invoke: Callable[[ResolvedModelConfig], R],
    model_name: str | None = None,
    is_candidate_available: Callable[[ChannelSnapshot], bool] | None = None,
    max_attempts_per_channel: int = 3,
    on_candidate_failure: Callable[[ChannelSnapshot, BaseException], None]
    | None = None,
) -> R:
    """§11.2 非流式编排（兼容口）：单 config + 渠道链形状，返回首个成功结果。

    内部构造 FailoverCandidate 走 run_candidate_fallback（签名与返回类型保持不变，
    membranes 组合编排成员传 model_name 锚点）。空/全被 cooldown 过滤 →
    NoAvailableChannelError；每渠道至多 max_attempts_per_channel 次（默认 3 = 1 首发
    + 2 瞬时重试，spec §11.2 "每候选重试 2 次"）；全耗尽 → ChannelSwitchExhaustedError
    （failures 为结构化渠道归因，原始错误挂 __cause__）。
    """
    hook = (
        None
        if is_candidate_available is None
        else (lambda candidate: is_candidate_available(candidate.channel))
    )
    failure_hook = (
        None
        if on_candidate_failure is None
        else (lambda candidate, exc: on_candidate_failure(candidate.channel, exc))
    )
    outcome = run_candidate_fallback(
        [
            FailoverCandidate(config=config, channel=channel, model_name=model_name)
            for channel in ordered_channels
        ],
        entry=config,
        tenant_id=tenant_id,
        cipher=cipher,
        invoke=invoke,
        is_candidate_available=hook,
        max_attempts_per_channel=max_attempts_per_channel,
        on_candidate_failure=failure_hook,
    )
    return outcome.result


async def run_with_channel_fallback_async(
    config: ModelConfigSnapshot,
    ordered_channels: list[ChannelSnapshot],
    *,
    tenant_id: UUID,
    cipher: CredentialCipher,
    invoke: Callable[[ResolvedModelConfig], Awaitable[R]],
    model_name: str | None = None,
    is_candidate_available: Callable[[ChannelSnapshot], bool] | None = None,
    max_attempts_per_channel: int = 3,
    on_candidate_failure: Callable[[ChannelSnapshot, BaseException], None]
    | None = None,
) -> R:
    """run_with_channel_fallback 的 async 态（异步宿主运行解析面，GC#11）。

    内部构造 FailoverCandidate 走 run_candidate_fallback_async；签名/返回类型不变。
    """
    hook = (
        None
        if is_candidate_available is None
        else (lambda candidate: is_candidate_available(candidate.channel))
    )
    failure_hook = (
        None
        if on_candidate_failure is None
        else (lambda candidate, exc: on_candidate_failure(candidate.channel, exc))
    )
    outcome = await run_candidate_fallback_async(
        [
            FailoverCandidate(config=config, channel=channel, model_name=model_name)
            for channel in ordered_channels
        ],
        entry=config,
        tenant_id=tenant_id,
        cipher=cipher,
        invoke=invoke,
        is_candidate_available=hook,
        max_attempts_per_channel=max_attempts_per_channel,
        on_candidate_failure=failure_hook,
    )
    return outcome.result
