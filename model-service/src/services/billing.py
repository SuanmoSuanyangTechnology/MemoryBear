"""Billing's input projections. Only the usage repository and locked quote adapter populate these."""
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from uuid import UUID


@dataclass(frozen=True)
class Usage:
    usage_record_id: int
    tenant_id: UUID
    event_id: UUID
    config_id: UUID
    channel_id: UUID | None
    model_base_id: UUID
    price_version_id: UUID
    public_model_name: str
    billing_type: str
    started_at: datetime  # UTC
    cutover_version: int
    billing_mode: str
    ledger_mode: str
    metering_state: str
    status: str
    delivered: bool  # independent delivery confirmed or entire logical result confirmed
    quantities: dict[str, int | str]
    units: dict[str, str]
    invocation_id: UUID
    business_source: str | None = None
    settled_at: datetime | None = None


@dataclass(frozen=True)
class Rate:
    unit: str
    base: int
    price: Decimal


@dataclass(frozen=True)
class Quote:
    price_version_id: UUID
    model_base_id: UUID
    billing_type: str
    currency: str
    rates: dict[str, Rate]
    effective_from: datetime
    effective_until: datetime | None = None


class BillingError(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def eligible(u: Usage) -> bool:
    return (u.billing_mode == 'platform' and u.ledger_mode == 'local'
            and u.metering_state == 'ready' and u.settled_at is None)


def _decimal(value) -> Decimal:
    if not isinstance(value, (str, int, Decimal)) or isinstance(value, bool):
        raise BillingError('calc_error')
    try:
        result = Decimal(value)
    except ArithmeticError as exc:
        raise BillingError('calc_error') from exc
    if not result.is_finite() or result < 0 or result >= 10**30 or result.as_tuple().exponent < -30:
        raise BillingError('calc_error')
    return result


CHARGEABLE = ('success', 'ok', 'fallback_succeeded', 'user_stopped')
OMNI_INPUT_KEYS = ('omni_text_input', 'omni_audio_input', 'omni_image_video_input')
OMNI_OUTPUT_KEYS = ('omni_text_only_output', 'omni_multimodal_output', 'omni_audio_output')
OMNI_KEYS = OMNI_INPUT_KEYS + OMNI_OUTPUT_KEYS


def resolve_status(row_status, terminal):
    """Per-attempt/batch outcome; a failed logical terminal never voids a
    successful independent batch, while a failed row is never chargeable."""
    if row_status == 'failed':
        return 'failed'
    if row_status in CHARGEABLE:
        return row_status
    if terminal in CHARGEABLE:
        return terminal
    return row_status if terminal == 'failed' or terminal is None else terminal


def snapshot(u: Usage, quote: Quote | None) -> dict:
    if not eligible(u) or u.status not in CHARGEABLE or u.delivered is not True:
        raise BillingError('review')
    if not u.channel_id or not u.invocation_id or not isinstance(u.started_at, datetime) or u.cutover_version < 1:
        raise BillingError('usage_missing')
    # datetime_utils imports the ORM, which itself imports datetime_utils during registration.
    from ..utils.datetime_utils import as_utc_aware
    started = as_utc_aware(u.started_at)
    if (not quote or not quote.rates or quote.currency != 'CNY'
            or not isinstance(quote.effective_from, datetime)
            or (quote.effective_until is not None and not isinstance(quote.effective_until, datetime))
            or quote.price_version_id != u.price_version_id or quote.model_base_id != u.model_base_id
            or quote.billing_type != u.billing_type or as_utc_aware(quote.effective_from) > started
            or (quote.effective_until is not None and started >= as_utc_aware(quote.effective_until))):
        raise BillingError('missing_price')
    if u.billing_type == 'usage' and set(quote.rates) not in (
        {'input_tokens', 'output_tokens'},
        {'input_tokens', 'output_tokens', 'cache_read_tokens'},
    ):
        raise BillingError('missing_price')
    if u.billing_type not in {'usage', 'per_call', 'embedding', 'rerank', 'asr', 'tts', 'omni'}:
        raise BillingError('calc_error')
    if set(quote.rates) - u.quantities.keys():
        raise BillingError('usage_missing')
    if set(u.quantities) != set(quote.rates):
        raise BillingError('missing_price')
    if u.billing_type == 'omni' and set(quote.rates) != set(OMNI_KEYS):
        raise BillingError('missing_price')
    quantities, prices, tokens = {}, {}, {}
    with localcontext() as ctx:
        ctx.prec = 100
        total = Decimal(0)
        for name, rate in quote.rates.items():
            if (not rate.unit or rate.unit != u.units.get(name) or type(rate.base) is not int
                    or not 0 < rate.base <= 2**63 - 1):
                raise BillingError('calc_error')
            if u.quantities[name] is None:
                raise BillingError('usage_missing')
            value = _decimal(u.quantities[name])
            if name in ('input_tokens', 'output_tokens', 'cache_read_tokens') or u.billing_type == 'omni':
                if value != int(value) or value >= 2**63:
                    raise BillingError('calc_error')
                if name == 'cache_read_tokens':
                    side = 'input_tokens'
                elif u.billing_type == 'omni':
                    side = 'input_tokens' if name in OMNI_INPUT_KEYS else 'output_tokens'
                else:
                    side = name
                tokens[side] = tokens.get(side, 0) + int(value)
                if tokens[side] >= 2**63:
                    raise BillingError('calc_error')
            price = _decimal(rate.price)
            total += value * price / rate.base
            quantities[name] = format(value, 'f')
            prices[name] = dict(unit=rate.unit, base=rate.base, price=format(price, 'f'))
        amount = total.quantize(Decimal('1e-12'), rounding=ROUND_HALF_UP)
        if amount >= 10**18:
            raise BillingError('calc_error')
    return dict(usage_record_id=u.usage_record_id, tenant_id=u.tenant_id, event_id=u.event_id,
                config_id=u.config_id, public_model_name=u.public_model_name, billing_type=u.billing_type,
                business_source=u.business_source, price_version_id=u.price_version_id,
                usage_details=dict(**quantities, invocation_id=str(u.invocation_id),
                                   channel_id=str(u.channel_id), model_base_id=str(u.model_base_id),
                                   started_at=started.replace(tzinfo=None).isoformat(), cutover_version=u.cutover_version),
                unit_prices=prices, amount=amount, currency=quote.currency, **tokens)
