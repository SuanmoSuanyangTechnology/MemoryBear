"""受管 SpeedBear 推理。先锁价登记，再向 ops-service 核验额度，确认版本后发送。"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
import traceback
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
from observability_core.logging import log_diagnostic
from observability_core.redaction import redact_extra_value, redact_for_log
from auth_sdk.billing import BillingTokens
from langchain_core.messages import BaseMessage
from pydantic import SecretStr
from redbear_model import ModelProvider, ModelType, UsageEvent, UsageStatus
from redbear_model.bindings import client as references
from redbear_model.contracts import ModelConfigSnapshot
from redbear_model.orchestration import is_switchable_channel_error, is_transient_channel_error
from redbear_model.providers.error_catalog import is_client_disconnect
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ..config import ModelServiceSettings
from ..errors import BizCode, BusinessException
from ..i18n import get_current_locale, translate
from ..models.model_supply import ModelPriceVersion
from ..models.models_model import ModelBase
from ..repositories import model_usage_repository as usage
from ..repositories.model_repository import ModelConfigRepository
from ..schemas.invoke_schema import EmbeddingParams, RerankParams
from ..utils.datetime_utils import to_timestamp_ms
from .billing_client import check_admission, credit_http_client
from .billing_reader import _tier
from .channel_cooldown import CooldownTracker
from .invoke_diagnostics import current_diagnostics
from .invoke_runner import upstream_finished
from .invoke_service import (
    InvokeAttribution,
    InvokeFailure,
    InvokeOutcome,
    _report_usage,
    quota_message,
)
from .model_pricing_rules import parse_decimal, sale_price_schema, unit_bases_for
from .model_pricing_service import ModelPricingService
from .platform_chat import (
    InferenceResult,
    PlatformParams,
    UpstreamStatus,
    UsageMode,
    chat_request,
    inference_result,
    read_stream,
)

logger = logging.getLogger(__name__)


_ECHO_FIELDS = frozenset({'request', 'requestbody', 'headers', 'body', 'payload', 'messages',
                          'prompt', 'input', 'documents', 'query', 'tools', 'cookies', 'cookie'})


def _mask_echo(value: Any) -> Any:
    if isinstance(value, dict):
        return {name: '***' if name.lower().replace('_', '').replace('-', '') in _ECHO_FIELDS
                else _mask_echo(item) for name, item in value.items()}
    if isinstance(value, list):
        return [_mask_echo(item) for item in value]
    return value


def _log_speedbear_failure(response: httpx.Response, event: UsageEvent, key: str) -> None:
    try:
        try:
            raw = response.json()
        except (ValueError, httpx.ResponseNotRead):
            raw = None
        extra = {}
        if response.status_code in (401, 403):
            try:
                text = response.text
                if raw is not None:
                    text = json.dumps(_mask_echo(redact_extra_value(raw)), ensure_ascii=False)
                text = redact_for_log(text.replace(key, '***') if key else text)
                encoded = text.encode('utf-8', errors='replace')
                if encoded:
                    extra['upstream_response'] = encoded[:8192].decode('utf-8', errors='ignore')
                    extra['upstream_response_truncated'] = len(encoded) > 8192
            except (httpx.ResponseNotRead, ValueError, RecursionError):
                extra['upstream_response_available'] = False
        elif raw is None and response.headers.get('content-type', '').split(';')[0].strip() == 'text/plain':
            try:
                raw = {'message': response.text}
            except httpx.ResponseNotRead:
                pass
        data = raw if isinstance(raw, dict) else {}
        error = data.get('error')
        detail = error if isinstance(error, dict) else data

        def field(*values: object) -> str | None:
            for value in values:
                if isinstance(value, (str, int)) and value != '':
                    text = str(value)
                    return (text.replace(key, '***') if key else text)[:512]
            return None

        log_diagnostic(logger, logging.ERROR, {
            **extra, 'event': 'speedbear_upstream_failed', 'channel_id': str(event.channel_id),
            'upstream_status': response.status_code,
            'upstream_request_id': field(response.headers.get('x-request-id'), data.get('request_id'),
                                         detail.get('request_id'), data.get('id')),
            'upstream_error_code': field(detail.get('error_code'), detail.get('code'), data.get('code')),
            'upstream_error_type': field(detail.get('type')),
            'upstream_message': field(detail.get('message'), detail.get('msg'), error,
                                      data.get('message'), data.get('msg'), data.get('detail')),
        }, secrets=(key,))
    except Exception:
        # Diagnostics must never change routing or settlement.
        return


@dataclass(frozen=True)
class Admission:
    allowed: bool | None
    reason: str | None = None
    expires_at: datetime | None = None
    ledger_mode: str | None = None
    cutover_version: int | None = None
    balance: Decimal | None = None
    overage_policy: str | None = None
    overage_amount: Decimal | None = None
    grace_used: Decimal | None = None
    limit: int | None = None

    @property
    def unsettled_limit(self) -> int:
        if self.limit is not None:
            return self.limit
        if self.balance is None or self.balance <= 0:
            return 1
        return 2 if self.balance < 1 else usage.MAX_UNSETTLED


@dataclass(frozen=True)
class PriceVersion:
    version_id: str
    model_id: str
    capability: str
    unit: str
    valid_from: datetime
    valid_until: datetime | None = None
    billing_type: str | None = None


@dataclass(frozen=True)
class SpeechModel:
    """语音使用独立目录和价格。未确认实耗响应头时只记录待核对用量。"""

    name: str
    model_id: str
    unit: str
    quantity_header: str | None = None


def _unavailable(message: str) -> InvokeFailure:
    return InvokeFailure(code=BizCode.SERVICE_UNAVAILABLE, message=message, retryable=False)


def _admission_unavailable() -> InvokeFailure:
    return InvokeFailure(
        code=BizCode.SERVICE_UNAVAILABLE,
        message="平台准入暂不可用",
        msg=translate("errors.invoke.admission_unavailable", get_current_locale()),
        retryable=False,
    )


def _unsettled_limit_error(admission: Admission | None = None) -> InvokeFailure:
    msg = None
    if (
        admission is not None
        and admission.balance is not None
        and admission.balance < 1
        and admission.unsettled_limit < usage.MAX_UNSETTLED
    ):
        msg = translate("errors.invoke.low_balance", get_current_locale())
    return InvokeFailure(
        code=BizCode.RATE_LIMITED, message="租户未结算调用已达上限", msg=msg, retryable=False
    )


def _catalog_price(
    db: Session, model_id: str, name: str, capability: str, at: datetime, unit: str
) -> PriceVersion:
    """复用生效售价接口的版本查询，只将版本和时间边界交给派发端。"""
    billing_types = {
        'llm': ('usage', 'omni'), 'omni': ('omni',), 'image': ('per_call',), 'video': ('per_call',),
        'asr': ('asr',), 'tts': ('tts',), 'embedding': ('embedding',), 'rerank': ('rerank',),
    }.get(capability)
    if not billing_types:
        raise ValueError('未知计量能力')
    model = db.scalar(
        select(ModelBase)
        .where(
            ModelBase.upstream_catalog_id == UUID(model_id),
            ModelBase.name == name,
            ModelBase.provider == ModelProvider.SPEEDBEAR,
            ModelBase.type == capability,
            ModelBase.billing_type.in_(billing_types),
            # Local delisting hides new binding entry points, but existing
            # platform configs stay callable while the upstream is available.
            ModelBase.is_deprecated.is_(False),
            ModelBase.upstream_missing_at.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    if model is None:
        raise ValueError("模型与受管目录不匹配")
    billing_type = model.billing_type
    metadata = model.upstream_metadata
    if metadata is not None and not isinstance(metadata, dict):
        raise ValueError("目录元数据无效")
    if metadata is not None and metadata.get("pricing_valid") is False:
        raise ValueError("模型成本价无效")
    lifecycle = (metadata or {}).get("lifecycle")
    if lifecycle is not None and (
        not isinstance(lifecycle, dict)
        or lifecycle.get("phase") == "retired"
        or lifecycle.get("is_callable") is False
    ):
        raise ValueError("上游模型不可用")
    # 生效售价接口会提交到期的调价。借用当前连接，提交边界仍由外层短事务控制。
    model_base_id = model.id
    at_ms = to_timestamp_ms(at)
    assert at_ms is not None
    with Session(bind=db.connection(), join_transaction_mode="rollback_only") as pricing:
        quote = ModelPricingService.effective_price(
            pricing, model_id=model_base_id, billing_type=billing_type, at_ms=at_ms
        )
    # 按接口给出的版本补查原单位和下一次调价边界，不在推理侧重新挑选版本。
    lookup_at = at.replace(tzinfo=None, microsecond=at.microsecond // 1000 * 1000)
    next_start = (
        select(func.min(ModelPriceVersion.effective_at))
        .where(
            ModelPriceVersion.model_base_id == model_base_id,
            ModelPriceVersion.billing_type == billing_type,
            ModelPriceVersion.effective_at > lookup_at,
        )
        .correlate(None)
        .scalar_subquery()
    )
    row, until = db.execute(
        select(ModelPriceVersion, next_start).where(
            ModelPriceVersion.id == UUID(quote["price_version_id"]),
            ModelPriceVersion.model_base_id == model_base_id,
            ModelPriceVersion.billing_type == billing_type,
        )
    ).one()
    if not all(isinstance(v, dict) for v in (row.cost_prices, row.unit_bases, row.sale_prices)):
        raise ValueError("价格版本结构无效")
    # 明确提供单位时，禁止把未知单位按计费类型兜底成百万 Token。
    raw_unit = row.cost_prices.get("unit")
    expected = unit_bases_for(row.cost_prices, billing_type if raw_unit is None else None)
    schema = sale_price_schema(row.cost_prices, billing_type)
    dimensions = tuple(item['key'] for item in schema['dimensions'])
    sale_tiers = row.sale_prices.get('tiers') if isinstance(row.sale_prices.get('tiers'), list) else []
    if (
        'cache_read' in dimensions
        and 'cache_read' not in row.sale_prices
        and not any(isinstance(tier, dict) and 'cache_read' in tier for tier in sale_tiers)
    ):
        dimensions = tuple(key for key in dimensions if key != 'cache_read')
    if (
        billing_type in ('embedding', 'rerank')
        and 'input' not in row.sale_prices
        and 'batch_input' in row.sale_prices
    ):
        dimensions = ('batch_input',)
    if billing_type in ('per_call', 'asr'):
        units = {'image': ('image', 'call'), 'video': ('second', 'call'), 'asr': ('second',)}
        basis = row.unit_bases.get(dimensions[0])
        if (not isinstance(basis, dict)
                or basis.get('unit') not in units.get(capability, ())
                or row.sale_prices.get('variants')):
            raise ValueError('售价单位或规格不匹配')
        unit = basis['unit']
    for key in dimensions:
        basis = row.unit_bases.get(key)
        if (
            not isinstance(basis, dict)
            or basis != expected.get(key)
            or basis.get("unit") != unit
            or type(basis.get("unit_size")) is not int
        ):
            raise ValueError("售价单位不匹配")
        if key in row.sale_prices:
            parse_decimal(row.sale_prices[key], key)
    costs, sales = row.cost_prices.get("tiers"), row.sale_prices.get("tiers", [])
    if not isinstance(sales, list) or (not sales and any(key not in row.sale_prices for key in dimensions)):
        raise ValueError("缺少生效的售价")
    if sales:
        # 结算优先采用阶梯。末档须覆盖上下文上限，未知上限须有无界档。
        if capability == "tts" or not isinstance(costs, list) or not costs:
            raise ValueError("阶梯价格不完整")
        _tier(row.sale_prices, model.context_length if model.context_length is not None else 0)
        if model.context_length is None and sales[-1]["max_tokens"] is not None:
            raise ValueError("阶梯价格未覆盖全部输入")
        for cost, sale in zip(costs, sales, strict=True):
            if not isinstance(cost, dict) or "max_tokens" not in cost or cost["max_tokens"] != sale["max_tokens"]:
                raise ValueError("阶梯价格区间不一致")
            for key in dimensions:
                if key not in cost:
                    raise ValueError("阶梯价格维度不完整")
                parse_decimal(sale.get(key), key)
    return PriceVersion(
        str(row.id),
        model_id,
        capability,
        unit,
        row.effective_at.replace(tzinfo=UTC),
        until.replace(tzinfo=UTC) if until is not None else None,
        billing_type,
    )


async def protected_write[T](work: Coroutine[Any, Any, T]) -> T:
    """请求取消后等待有界回写结束，避免会话先归还。"""
    task = asyncio.create_task(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Repeated cancellation must not interrupt the bounded release or suppress
        # the original cancellation signal while this session is still in use.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error('platform final write failed during cancellation error=%s', type(error).__name__)
        raise


async def _confirm_write(write: Callable[[], Awaitable[bool]]) -> None:
    # Replay the same receipt and timestamp before dispatching any further batch.
    if not await write() and not await write():
        raise _unavailable("平台用量状态未确认")


async def _publish(event: UsageEvent) -> None:
    try:
        async with asyncio.timeout(1):
            await _report_usage(event)
    except TimeoutError:
        logger.warning("platform usage notification timed out event=%s", event.event_id)


@dataclass
class PlatformCall:
    """一次推理共用原绑定和调用 ID。只有真正开始下一次发送，才接替上次的业务终态。"""

    db: AsyncSession
    tenant_id: UUID
    config_id: UUID
    attribution: InvokeAttribution
    tracker: CooldownTracker
    sink: asyncio.Queue[dict[str, Any]] | None
    idle_s: float | None
    probe: Literal["validation", "inspection"] | None = None
    invocation_id: UUID = field(default_factory=lambda: uuid4())
    logical_started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    batch_index: int = 1
    binding: usage.Binding | None = None
    workspace_id: UUID | None = None
    attempts: int = 0
    switched: bool = False
    more_batches: bool = False
    dimension: int | None = None
    previous: tuple[usage.Attempt, UsageEvent] | None = None

    def __post_init__(self) -> None:
        if self.attribution.invocation_id is not None:
            self.invocation_id = self.attribution.invocation_id

    def begin_attempt(self, *, platform: bool = True) -> int:
        # Private routes do not write a platform terminal for this invocation.
        if platform:
            self.previous = None
        self.attempts += 1
        return self.attempts

    async def check_binding(self) -> usage.Binding:
        try:
            current = await usage.platform_binding(self.db, self.tenant_id)
            await self.db.commit()
            if self.binding is None and current is not None:
                attr = self.attribution
                app_id = attr.resource_id if attr.resource_type == "app" else None
                if app_id is not None or attr.workspace_id is not None:
                    self.workspace_id = await asyncio.to_thread(
                        references.verified_workspace, self.tenant_id, attr.workspace_id, app_id
                    )
        except (SQLAlchemyError, OSError, TimeoutError, references.Unavailable) as exc:
            await self.db.rollback()
            raise _unavailable("平台渠道核验失败") from exc
        # 复核原渠道的当前授权，冷却时间仅用于本次选路。
        if current is None or (
            self.binding is not None and current.channel_id != self.binding.channel_id
        ):
            raise InvokeFailure(code=BizCode.FORBIDDEN, message="平台渠道不可用", retryable=False)
        if self.probe and self.attribution.workspace_id != self.workspace_id:
            raise InvokeFailure(code=BizCode.FORBIDDEN, message="试调空间与租户不匹配")
        self.binding = current
        return current

    async def end_previous(self, *, success: bool = False) -> UsageEvent:
        assert self.previous is not None
        attempt, event = self.previous
        if not success and event.status != UsageStatus.FAILED:
            event = event.model_copy(
                update={
                    "status": UsageStatus.FAILED,
                    "input_tokens": 0,
                    "error_type": "InvokeFailure",
                }
            )
        await _confirm_write(partial(
            usage.complete_call, self.db, attempt, event.status.value, datetime.now(UTC).replace(tzinfo=None)
        ))
        self.previous = None
        await _publish(event)
        return event


class PlatformInference:
    def __init__(
        self,
        settings: ModelServiceSettings,
        prices: Callable[[str, str, datetime], Awaitable[Sequence[PriceVersion]]] | None = None,
        *,
        catalog: Mapping[UUID, tuple[str, str]] | None = None,
        admit: Callable[[UUID, UUID], Awaitable[Admission]] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        inspection: tuple[UUID, SecretStr] | None = None,
        input_usage: Mapping[tuple[UUID, str], frozenset[str]] | None = None,
        stream_usage: Mapping[UUID, UsageMode] | None = None,
        speech_models: Mapping[UUID, SpeechModel] | None = None,
    ) -> None:
        self._settings = settings
        # 替代查价器和免计费巡检也必须有独立的受管目录，不能只信任配置副本。
        if catalog is None and (prices is not None or inspection is not None):
            raise ValueError("需要显式提供受管目录")
        self._catalog = catalog
        self._speech_models = speech_models or {}
        self._inspection = inspection
        self._input_usage = input_usage
        self._stream_usage = stream_usage
        self._admit = admit
        self._cutover_versions: dict[UUID, int] = {}
        self._credit_client: httpx.AsyncClient | None = None
        self.credit_tokens = BillingTokens(
            "model-service", settings.identity_service_base_url,
            settings.model_service_billing_credential.get_secret_value(),
        )
        self._prices = prices
        self._slots = asyncio.Semaphore(
            min(settings.model_concurrency, settings.model_http_max_connections)
        )
        # 只复用连接池。直接使用传输层，不保存 Cookie、不处理重定向、不隐式重试。
        self._transport = transport or httpx.AsyncHTTPTransport(
            trust_env=False,
            limits=httpx.Limits(max_connections=settings.model_http_max_connections),
        )

    def permits_inspection(self, tenant: UUID, token: str) -> bool:
        if self._inspection is None or tenant != self._inspection[0]:
            return False
        expected = self._inspection[1].get_secret_value()
        return bool(expected.strip()) and secrets.compare_digest(expected.encode(), token.encode())

    async def aclose(self) -> None:
        try:
            if self._credit_client is not None:
                await self._credit_client.aclose()
        finally:
            try:
                await self.credit_tokens.aclose()
            finally:
                await self._transport.aclose()

    async def _credit_admission(
        self,
        tenant_id: UUID,
        *,
        config_id: UUID | None = None,
        model_base_id: str | None = None,
        capability: str | None = None,
        model_name: str | None = None,
        registration_version: int | None = None,
        unsettled_count: int | None = None,
    ) -> Admission:
        if self._credit_client is None:
            self._credit_client = credit_http_client(
                self._settings.ops_service_base_url, self.credit_tokens
            )
        result = await check_admission(
            tenant_id,
            client=self._credit_client,
            tokens=self.credit_tokens,
            config_id=config_id,
            model_base_id=model_base_id,
            capability=capability,
            model_name=model_name,
            registration_version=registration_version,
            unsettled_count=unsettled_count,
        )
        if result.ledger_mode == 'local' and type(result.cutover_version) is int:
            self._cutover_versions[tenant_id] = result.cutover_version
        reason = {
            "CREDIT_INSUFFICIENT": "quota_exceeded",
            "UNSETTLED_LIMIT": "unsettled_limit",
        }.get(result.reason)
        expires_at = None
        if result.expires_at is not None:
            expires_at = datetime.fromtimestamp(result.expires_at / 1000, tz=UTC)
        return Admission(
            result.allowed,
            reason,
            expires_at=expires_at,
            ledger_mode=result.ledger_mode,
            cutover_version=result.cutover_version,
            balance=result.balance,
            overage_policy=result.overage_policy,
            overage_amount=result.overage_amount,
            grace_used=result.grace_used,
            limit=result.unsettled_limit,
        )

    async def _authorize(
        self,
        tenant_id: UUID,
        event_id: UUID,
        *,
        config_id: UUID | None = None,
        model_base_id: str | None = None,
        capability: str | None = None,
        model_name: str | None = None,
        unsettled_count: int | None = None,
    ) -> Admission:
        try:
            async with asyncio.timeout(self._settings.speedbear_timeout):
                if self._admit is None:
                    decision = await self._credit_admission(
                        tenant_id,
                        config_id=config_id,
                        model_base_id=model_base_id,
                        capability=capability,
                        model_name=model_name,
                        registration_version=self._cutover_versions.get(tenant_id),
                        unsettled_count=unsettled_count,
                    )
                else:
                    decision = await self._admit(tenant_id, event_id)
        except Exception as exc:
            # 依赖错误可能包含请求头或上游正文，仅记录异常类型。
            if self._admit is None:
                self._cutover_versions.pop(tenant_id, None)
            logger.warning("platform admission failed error=%s", type(exc).__name__)
            decision = None
        if not isinstance(decision, Admission):
            raise _admission_unavailable()
        if decision.allowed is False and decision.reason == "quota_exceeded":
            raise InvokeFailure(
                code=BizCode.QUOTA_EXCEEDED,
                message="额度不足",
                msg=translate("errors.invoke.low_balance", get_current_locale()),
                retryable=False,
            )
        if decision.allowed is False and decision.reason == "unsettled_limit":
            raise _unsettled_limit_error(decision)
        if decision.allowed is False and decision.reason == "restricted":
            raise InvokeFailure(code=BizCode.FORBIDDEN, message="账户受限", retryable=False)
        if decision.allowed is not True or decision.reason is not None:
            raise _admission_unavailable()
        if decision.expires_at is not None and (
            not isinstance(decision.expires_at, datetime)
            or decision.expires_at.tzinfo is None
            or decision.expires_at <= datetime.now(UTC)
        ):
            raise _admission_unavailable()
        return decision

    async def _price(
        self, db: AsyncSession, model_id: str, name: str, capability: str, at: datetime, unit: str
    ) -> PriceVersion:
        if self._prices is None:
            try:
                async with asyncio.timeout(self._settings.speedbear_timeout), db.begin():
                    return await db.run_sync(_catalog_price, model_id, name, capability, at, unit)
            except (BusinessException, SQLAlchemyError, TimeoutError, ValueError, KeyError) as exc:
                raise _unavailable("平台价格版本不可用") from exc
        try:
            async with asyncio.timeout(self._settings.speedbear_timeout):
                versions = await self._prices(model_id, capability, at)
            active = [
                p
                for p in versions
                if p.valid_from <= at and (p.valid_until is None or at < p.valid_until)
            ]
            if len(active) == 1:
                price = active[0]
                allowed_units = {
                    'image': {'image', 'call'},
                    'video': {'second', 'call'},
                    'asr': {'second'},
                    'tts': {'second', 'minute', 'token', 'character'},
                }.get(capability, {'token'})
                if (
                    price.model_id == model_id
                    and price.capability == capability
                    and price.unit in allowed_units
                    and isinstance(price.version_id, str)
                    and price.version_id.strip()
                ):
                    return price
        except Exception as exc:
            logger.warning("platform price lookup failed error=%s", type(exc).__name__)
        raise _unavailable("平台价格版本不可用")

    def _gateway(self, entry: ModelConfigSnapshot, model_id: object) -> httpx.URL:
        if (
            entry.provider != ModelProvider.SPEEDBEAR
            or entry.custom_channel_id is not None
            or not entry.is_active
            or entry.is_deprecated
            or type(model_id) not in (int, str)
            or not str(model_id).strip()
            or (
                self._catalog is not None
                and self._catalog.get(entry.model_config_id) != (entry.name, str(model_id))
            )
            or entry.config
        ):
            raise _unavailable("平台模型配置不可用")
        try:
            base = httpx.URL(self._settings.speedbear_base_url)
        except httpx.InvalidURL:
            raise _unavailable("平台推理地址无效") from None
        if base.scheme != "https" or not base.host or base.userinfo or base.query or base.fragment:
            raise _unavailable("平台推理地址无效")
        return base

    async def speech(
        self, call: PlatformCall, channel_id: UUID, model_name: str, text: str, voice: str
    ) -> AsyncGenerator[bytes]:
        """按受管目录选择合成模型。语音只有一笔实耗，不发布对话统计事件。"""
        from .channel_registry import SOURCE, PlatformMember, platform_candidates, platform_model_id

        denied = InvokeFailure(code=BizCode.FORBIDDEN, message="语音模型或渠道不可用")
        row = await ModelConfigRepository.get_by_id_async(
            call.db, call.config_id, tenant_id=call.tenant_id
        )
        if row is None or row.custom_channel_id is not None:
            raise denied
        entry = SOURCE.config_snapshot(row)
        if not entry.is_active or entry.is_deprecated or entry.profile.type != ModelType.LLM:
            raise denied
        model_id = platform_model_id(row)
        if entry.provider == ModelProvider.COMPOSITE:
            routes = await platform_candidates(call.db, entry, call.tenant_id)
            if not routes or not isinstance(routes[0], PlatformMember) or routes[0].config is None:
                raise denied
            entry, model_id = routes[0].config, routes[0].model_id
        if (
            entry.provider != ModelProvider.SPEEDBEAR
            or entry.name != model_name
            or entry.profile.type != ModelType.LLM
        ):
            raise denied
        base = self._gateway(entry, model_id)
        speech = self._speech_models.get(entry.model_config_id)
        if speech is None and self._prices is None:
            # 沿用原应用请求的 tts-1，只有目录中唯一、独立定价的同名合成模型可用。
            rows = await call.db.execute(
                select(ModelBase.upstream_catalog_id, ModelBase.cost_prices)
                .where(
                    ModelBase.name == "tts-1",
                    ModelBase.provider == ModelProvider.SPEEDBEAR,
                    ModelBase.type == "tts",
                    ModelBase.billing_type == "tts",
                    ModelBase.is_deprecated.is_(False),
                    ModelBase.upstream_missing_at.is_(None),
                    ModelBase.upstream_catalog_id.is_not(None),
                )
                .limit(2)
            )
            matches = rows.all()
            if len(matches) == 1 and isinstance(matches[0].cost_prices, dict):
                basis = unit_bases_for(matches[0].cost_prices, "tts").get("input")
                if basis is not None:
                    speech = SpeechModel(
                        "tts-1", str(matches[0].upstream_catalog_id), basis["unit"]
                    )
        if (
            speech is None
            or not speech.name.strip()
            or not speech.model_id.strip()
            or speech.unit not in {"character", "second"}
        ):
            raise _unavailable("平台语音模型或计价单位不可用")
        request = httpx.Request(
            "POST",
            str(base).rstrip("/") + "/api/v1/audio/speech",
            json={"model": speech.name, "input": text, "voice": voice},
            extensions={"timeout": httpx.Timeout(self._settings.llm_timeout).as_dict()},
        )
        await call.db.commit()
        async with self._slots:
            prepared = await self._reserve(
                call, entry, speech.model_id, False, speech=speech, channel_id=channel_id
            )
            assert prepared is not None
            attempt, key, _price = prepared
            request.headers["Authorization"] = "Bearer " + key
            start = time.monotonic()
            receipt: dict[str, str | int] = {"unit": speech.unit}
            response = None
            started = complete = False
            try:
                response = await self._transport.handle_async_request(request)
                if (
                    response.status_code != 200
                    or response.headers.get("content-type", "").split(";")[0].strip().lower()
                    != "audio/mpeg"
                ):
                    raise _unavailable("平台语音合成失败")
                raw = (
                    response.headers.get(speech.quantity_header, "")
                    if speech.quantity_header
                    else ""
                )
                if raw.isascii() and raw.isdecimal() and len(raw) <= 18:
                    receipt["quantity"] = int(raw)
                elif not speech.quantity_header:
                    receipt["reason"] = "unverified_usage"
                else:
                    receipt["reason"] = "missing_or_invalid_usage"
                async for chunk in response.aiter_bytes():
                    if chunk:
                        started = True
                        yield chunk
                if not started:
                    raise _unavailable("平台语音为空")
                complete = True
            except InvokeFailure:
                raise
            except Exception as exc:
                raise _unavailable("平台语音合成失败") from exc
            finally:
                del request.headers["Authorization"]
                try:
                    if response is not None and not response.is_closed:
                        async with asyncio.timeout(1):
                            await response.aclose()
                except Exception:
                    logger.warning("platform speech response close failed")
                finally:
                    write = partial(
                        usage.finish, call.db, attempt,
                        status="ok" if complete else "failed",
                        state="ready" if complete and "quantity" in receipt else "review",
                        input_tokens=None,
                        output_tokens=None,
                        latency_ms=int((time.monotonic() - start) * 1000),
                        error_type=None if complete else "SpeechInterrupted",
                        receipt=receipt,
                        completed_at=datetime.now(UTC).replace(tzinfo=None),
                    )
                    try:
                        await protected_write(_confirm_write(write))
                    except InvokeFailure:
                        if complete:
                            raise
                        # Preserve the original stream failure, cancellation or GeneratorExit.
                        logger.error('speech usage unconfirmed event=%s', attempt.event.event_id)

    async def invoke(
        self,
        call: PlatformCall,
        entry: ModelConfigSnapshot,
        model_id: object,
        params: PlatformParams,
        messages: list[BaseMessage],
        timeout_s: float | None,
        *,
        has_next: bool,
        skip_if_cooled: bool,
    ) -> InvokeOutcome | None:
        base = self._gateway(entry, model_id)
        # SpeedBear 沿用末帧累计用量。向量和重排的 total_tokens 按输入量记录。
        fields = (
            frozenset({"prompt_tokens", "input_tokens", "total_tokens"})
            if self._input_usage is None
            else self._input_usage.get((entry.model_config_id, entry.profile.type), frozenset())
        )
        mode: UsageMode | None = (
            "cumulative" if self._stream_usage is None else self._stream_usage.get(entry.model_config_id)
        )
        try:
            if isinstance(params, EmbeddingParams):
                if params.input is None:
                    raise ValueError("text only")
                outbound = httpx.Request(
                    "POST",
                    str(base).rstrip("/") + "/api/v1/embeddings",
                    json={"model": entry.name, "input": params.input, "encoding_format": "float"},
                )
            elif isinstance(params, RerankParams):
                if params.documents is None:
                    raise ValueError("text only")
                outbound = httpx.Request(
                    "POST",
                    str(base).rstrip("/") + "/api/v1/rerank",
                    json={
                        "model": entry.name,
                        "query": params.query,
                        "documents": params.documents,
                        "top_n": params.top_n if params.top_n is not None else 3,
                    },
                )
            else:
                outbound = chat_request(base, entry, params, messages, stream=call.sink is not None)
        except (TypeError, ValueError, KeyError) as exc:
            raise InvokeFailure(code=BizCode.INVALID_PARAMETER, message="推理参数无效") from exc
        # 队列中的只读事务不能占用在途请求回写所需的连接。
        if self._slots.locked() and call.db.in_transaction():
            await call.db.commit()
        async with self._slots:
            number = 0
            while True:
                number += 1
                prepared = await self._reserve(call, entry, str(model_id), skip_if_cooled)
                if prepared is None:
                    return None
                attempt, key, price = prepared
                call.begin_attempt()
                diagnostics = current_diagnostics()
                if diagnostics is not None:
                    diagnostics.start_platform_candidate(
                        config_id=entry.model_config_id,
                        provider=entry.provider,
                        model_name=entry.name,
                        channel_id=attempt.event.channel_id,
                        base_url=str(base),
                        attempt_no=call.attempts,
                        secret=key,
                    )
                start = time.monotonic()
                result = await self._send(
                    call,
                    outbound,
                    key,
                    timeout_s,
                    mode,
                    params,
                    fields,
                    event=attempt.event,
                    billing_type=price.billing_type,
                )
                elapsed = int((time.monotonic() - start) * 1000)
                if (
                    diagnostics is not None
                    and result.data is None
                    and result.error_type != "CancelledError"
                ):
                    diagnostics.platform_provider_failure(
                        error=result.error,
                        upstream_url=str(outbound.url),
                    )
                if isinstance(params, EmbeddingParams) and result.data is not None:
                    dimension = result.data["usage"]["dimension"]
                    if call.dimension is not None and call.dimension != dimension:
                        result.data = None
                        result.error_type = "InvalidProviderResponseError"
                    else:
                        call.dimension = dimension
                error = result.error
                retry = switch = disconnected = False
                quota = None
                if isinstance(error, UpstreamStatus):
                    disconnected = is_client_disconnect(error.status_code, error.error_code)
                    switch = not disconnected and is_switchable_channel_error(error)
                    if error.status_code == 402 and not switch and not disconnected:
                        quota = quota_message(error.error_code)
                elif (
                    result.error_type != "InvalidProviderResponseError"
                    and error is not None
                    and is_transient_channel_error(error)
                ):
                    retry = not call.probe and number < 3
                    switch = not retry
                continuing = (
                    retry
                    or (switch and has_next)
                    or (call.more_batches and result.data is not None)
                )
                if not continuing:
                    upstream_finished()
                event = await protected_write(
                    self._finish(call, attempt, result, elapsed, continuing)
                )
                if result.error_type == "CancelledError":
                    raise asyncio.CancelledError
                if result.data is not None:
                    return InvokeOutcome(data=result.data, usage_event=event, status=event.status)
                if not call.probe and switch and error is not None and event.channel_id is not None:
                    call.tracker.record_channel(
                        event.channel_id, call.tenant_id, entry.provider, error
                    )
                if retry:
                    continue
                if switch and has_next:
                    return None
                code = BizCode.SERVICE_UNAVAILABLE
                http_status = 504 if result.error_type == "TimeoutError" else 502
                message = "平台推理请求失败"
                if quota:
                    code, http_status, message = BizCode.QUOTA_EXCEEDED, 402, "额度不足"
                elif isinstance(error, UpstreamStatus) and error.sampling is not None:
                    code, http_status = BizCode.INVALID_PARAMETER, 400
                    parameter, value = error.sampling
                    hint_key = (
                        "errors.invoke.sampling_unsupported"
                        if value is None
                        else "errors.invoke.sampling"
                    )
                    message = translate(
                        hint_key, get_current_locale(), field=parameter, value=value
                    )
                elif isinstance(error, UpstreamStatus) and error.status_code == 403:
                    if error.error_code == "AUTH_MODEL_NOT_AVAILABLE":
                        message = translate("errors.invoke.unavailable", get_current_locale())
                    elif error.error_code == "AUTH_PRICING_GROUP_DENIED":
                        message = translate("errors.invoke.pricing_group", get_current_locale())
                failure = InvokeFailure(
                    code=code,
                    message=message,
                    msg=quota or message,
                    silent=disconnected,
                    retryable=False,
                    http_status=http_status,
                    attempts=call.attempts,
                    channel_id=event.channel_id,
                    usage_event=event,
                )
                if error is not None:
                    raise failure from error
                raise failure

    async def _reserve(
        self,
        call: PlatformCall,
        entry: ModelConfigSnapshot,
        model_id: str,
        skip_if_cooled: bool,
        *,
        speech: SpeechModel | None = None,
        channel_id: UUID | None = None,
    ) -> tuple[usage.Attempt, str, PriceVersion] | None:
        attribution = call.attribution
        app_id = attribution.resource_id if attribution.resource_type == "app" else None
        # 只有已确认未发且跨越有效期，才允许重新取得一次授权。
        for _ in range(2):
            binding = await call.check_binding()
            if speech is not None and (
                channel_id != binding.channel_id
                or (
                    attribution.workspace_id is not None
                    and call.workspace_id != attribution.workspace_id
                )
            ):
                raise InvokeFailure(code=BizCode.FORBIDDEN, message="语音渠道或空间不匹配")
            until = binding.cooldown_until_ms
            if skip_if_cooled and until is not None and until > int(time.time() * 1000):
                return None
            event_id = uuid4()
            inspection = call.probe == "inspection"
            key = self._settings.speedbear_inference_api_key.get_secret_value()
            if not key or not key.isascii() or not key.isprintable() or " " in key:
                raise _unavailable("平台推理配置不可用")
            at = datetime.now(UTC)
            logical_at = call.logical_started_at
            capability = "tts" if speech else entry.profile.type.value
            event = UsageEvent(
                event_id=event_id,
                tenant_id=call.tenant_id,
                source_service=attribution.source_service[:32],
                config_id=call.config_id,
                channel_id=binding.channel_id,
                provider=entry.provider,
                model_name=speech.name if speech else entry.name,
                capability=entry.profile.type,
                attempts=call.attempts + 1,
                stream=speech is not None or call.sink is not None,
                request_id=attribution.request_id[:64]
                if attribution.request_id is not None
                else None,
                resource_type="app" if call.workspace_id and app_id else None,
                resource_id=app_id if call.workspace_id else None,
            )
            if inspection:
                # 巡检没有租户价格版本。只在收尾时记录一次独立的非消费明细。
                return usage.Attempt(
                    event, call.invocation_id, None, at, None, source="probe",
                    started_at=logical_at, batch_index=call.batch_index,
                ), key
            price = await self._price(
                call.db,
                model_id,
                event.model_name,
                capability,
                logical_at,
                speech.unit if speech else "token",
            )
            attempt = usage.Attempt(
                event, call.invocation_id, price.version_id, at, call.workspace_id,
                started_at=logical_at, batch_index=call.batch_index,
            )
            try:
                count = await usage.reserve(call.db, binding, attempt, capability=capability)
            except usage.AdmissionLimit as exc:
                raise _unsettled_limit_error() from exc
            if not count:
                raise _unavailable("平台用量预写失败")
            dispatched = False
            retry_expired = False
            try:
                admission = await self._authorize(
                    call.tenant_id,
                    event_id,
                    config_id=call.config_id,
                    model_base_id=str(model_id),
                    capability=capability,
                    model_name=event.model_name,
                    unsettled_count=count,
                )
                version = admission.cutover_version
                if admission.ledger_mode != 'local' or type(version) is not int or version < 1:
                    raise _admission_unavailable()
                if count > admission.unsettled_limit:
                    raise _unsettled_limit_error(admission)
                if not await usage.authorize_dispatch(call.db, attempt, version, binding):
                    raise _unavailable("平台用量状态未确认")
                now = datetime.now(UTC)
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise asyncio.CancelledError
                deadlines = (admission.expires_at,)
                if all(t is None or t > now for t in deadlines):
                    if not await usage.begin_dispatch(call.db, attempt, version):
                        raise _unavailable("平台用量出站权未确认")
                    if task is not None and task.cancelling():
                        raise asyncio.CancelledError
                    now = datetime.now(UTC)
                    if all(t is None or t > now for t in deadlines):
                        dispatched = True
                        return attempt, key, price
                retry_expired = True
            except (SQLAlchemyError, OSError, TimeoutError) as exc:
                raise _unavailable("平台用量状态未确认") from exc
            finally:
                if not dispatched:
                    try:
                        recorded = await protected_write(usage.finish(
                            call.db, attempt, status='failed', state='not_applicable',
                            input_tokens=None, output_tokens=None, latency_ms=0, error_type=None,
                            receipt={'reason': 'not_sent'}, completed_at=None,
                        ))
                    except Exception as exc:
                        logger.error('platform release failed event=%s error=%s', event_id, type(exc).__name__)
                        recorded = False
                    if not recorded:
                        logger.error('platform release unconfirmed event=%s', event_id)
                        # Only raise when there is no original error/cancellation to propagate.
                        if retry_expired:
                            raise _unavailable("平台用量状态未确认")
            if retry_expired:
                call.attempts += 1
        raise _unavailable("平台准入或价格版本已过期")

    async def _send(
        self,
        call: PlatformCall,
        request: httpx.Request,
        key: str,
        timeout_s: float | None,
        mode: UsageMode | None,
        params: PlatformParams,
        fields: frozenset[str],
        *,
        event: UsageEvent,
        billing_type: str | None = None,
    ) -> InferenceResult:
        timeout = httpx.Timeout(self._settings.llm_timeout)
        if call.probe:
            timeout.connect = self._settings.model_validation_connect_timeout
        request.extensions["timeout"] = timeout.as_dict()
        request.headers["Authorization"] = "Bearer " + key
        response = None
        result = InferenceResult()
        try:
            async with asyncio.timeout(timeout_s) as first:
                response = await self._transport.handle_async_request(request)
                # 只把字节迭代器交给解码器。HTTPX 在 EOF 隐式关闭，真正的连接在计时外关闭。
                body = response
                if not response.is_closed and isinstance(response.stream, httpx.AsyncByteStream):
                    body = httpx.Response(
                        response.status_code,
                        headers=response.headers,
                        content=aiter(response.stream),
                    )
                if call.sink is not None and body.is_success:
                    await read_stream(
                        body, key, result, call.sink, first, call.idle_s, mode,
                        billing_type=billing_type,
                    )
                else:
                    await body.aread()
                    if body.is_success and not call.more_batches:
                        upstream_finished()
                    result = inference_result(
                        body, key, params, fields, billing_type=billing_type
                    )
        except asyncio.CancelledError:
            result.error_type = "CancelledError"
        except (httpx.TimeoutException, TimeoutError) as exc:
            result.error_type = "TimeoutError"
            if not result.started:
                timeout_error = TimeoutError()
                timeout_error.__cause__ = exc
                result.error = timeout_error
        except (httpx.NetworkError, httpx.RemoteProtocolError, ConnectionError) as exc:
            result.error_type = "ConnectionError"
            if not result.started:
                connection_error = ConnectionError()
                connection_error.__cause__ = exc
                result.error = connection_error
        except Exception as exc:
            result.error_type = "InvalidProviderResponseError"
            result.error = exc
            try:
                # Exception text and locals can contain user content. Keep only frame locations.
                missing = exc.args[0] if isinstance(exc, KeyError) and exc.args else None
                if not (isinstance(missing, str) and len(missing) <= 64
                        and missing.isascii() and missing.isidentifier()):
                    missing = None
                request_id = result.receipt.get('request_id')
                if not request_id and response is not None:
                    receipt = InferenceResult()
                    receipt.keep_request_id(response.headers.get('x-request-id'), key)
                    request_id = receipt.receipt.get('request_id')
                log_diagnostic(logger, logging.ERROR, {
                    'event': 'platform_provider_response_failed',
                    'message': f'platform provider response failed error={type(exc).__name__}',
                    'error_type': type(exc).__name__, 'missing_field': missing,
                    'channel_id': str(event.channel_id), 'upstream_request_id': request_id,
                    'upstream_status': response.status_code if response is not None else None,
                    'stack': [f'{frame.f_code.co_filename}:{line} in {frame.f_code.co_name}'
                              for frame, line in traceback.walk_tb(exc.__traceback__)],
                }, secrets=(key,))
            except Exception:
                logger.warning("platform provider response failed error=%s", type(exc).__name__)
        finally:
            del request.headers["Authorization"]
            if response is not None and not response.is_closed:
                try:
                    async with asyncio.timeout(1):
                        await response.aclose()
                except asyncio.CancelledError:
                    result.error_type = "CancelledError"
                except Exception:
                    logger.warning("platform response close failed")
        if response is not None and not response.is_success and event.provider == ModelProvider.SPEEDBEAR:
            _log_speedbear_failure(body, event, key)
        if response is not None and "request_id" not in result.receipt:
            result.keep_request_id(response.headers.get("x-request-id"), key)
        # 传输层可能在取消后才交还已读响应。只保留回执，不能交付或继续下一批。
        task = asyncio.current_task()
        if result.error_type == "CancelledError" or (task is not None and task.cancelling()):
            result.data = result.error = None
            result.error_type = "CancelledError"
        # 已收到明确 HTTP 错误时，读错误正文超时不能将其降级为可重试连接故障。
        if (
            response is not None
            and not response.is_success
            and result.error is not None
            and result.error_type in ("TimeoutError", "ConnectionError")
        ):
            result.error = UpstreamStatus(
                response.status_code,
                None,
                provider_request_id=result.provider_request_id,
                key=key,
            )
            result.error_type = "HTTPStatusError"
        return result

    @staticmethod
    async def _finish(
        call: PlatformCall,
        attempt: usage.Attempt,
        result: InferenceResult,
        elapsed: int,
        continuing: bool,
    ) -> UsageEvent:
        ok = result.data is not None
        status = UsageStatus.OK if ok else UsageStatus.FAILED
        terminal = UsageStatus.FALLBACK_SUCCEEDED if ok and call.switched else status
        # Validation reserves a local usage record like ordinary inference. Only
        # inspection creates a non-billable probe attempt without a reservation.
        inspection = attempt.source == "probe"
        state = "ready" if ok and "reason" not in result.receipt else "review"
        write = partial(
            usage.finish,
            call.db,
            attempt,
            status=status.value,
            state="not_applicable" if inspection else state,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            latency_ms=elapsed,
            error_type=result.error_type,
            receipt=result.receipt,
            completed_at=None
            if continuing or inspection
            else datetime.now(UTC).replace(tzinfo=None),
            call_status=terminal.value,
        )
        if inspection:
            await write()
        else:
            try:
                await _confirm_write(write)
            except InvokeFailure:
                if result.error_type == 'CancelledError':
                    logger.error('platform usage unconfirmed after cancellation event=%s', attempt.event.event_id)
                    raise asyncio.CancelledError
                raise
        event = attempt.event.model_copy(
            update={
                "input_tokens": result.input_tokens
                if ok and result.input_tokens is not None
                else 0,
                "output_tokens": result.output_tokens
                if ok and result.output_tokens is not None
                else 0,
                "latency_ms": elapsed,
                "status": terminal,
                "error_type": result.error_type,
                "ts_ms": int(time.time() * 1000),
            }
        )
        if inspection:
            return event
        if continuing:
            call.previous = (attempt, event)
        else:
            await _publish(event)
        return event
