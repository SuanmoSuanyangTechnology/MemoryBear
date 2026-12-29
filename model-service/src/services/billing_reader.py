"""Read-only pricing preview. A ready page is not a lease or proof of settlement."""
from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.model_supply import ModelPriceVersion as Price
from ..models.model_usage_record import ModelUsageRecord as Record
from ..repositories.model_usage_repository import ready_page
from .billing import (
    CHARGEABLE,
    OMNI_INPUT_KEYS,
    OMNI_KEYS,
    OMNI_OUTPUT_KEYS,
    BillingError,
    Quote,
    Rate,
    Usage,
    _decimal,
    resolve_status,
    snapshot,
)


@dataclass(frozen=True)
class Preview:
    usage_record_id: int
    reason: str | None = None
    detail: dict | None = None


def _tier(sale, length):
    tiers = sale.get('tiers', [])
    if not isinstance(tiers, list):
        raise BillingError('missing_price')
    if not tiers:
        return sale
    if type(length) is not int or length < 0:
        raise BillingError('usage_missing')
    previous, selected = -1, None
    for index, tier in enumerate(tiers):
        if not isinstance(tier, dict) or 'max_tokens' not in tier:
            raise BillingError('missing_price')
        ceiling = tier['max_tokens']
        if ceiling is None:
            if index != len(tiers) - 1:
                raise BillingError('missing_price')
        elif type(ceiling) is not int or ceiling <= previous:
            raise BillingError('missing_price')
        if selected is None and (ceiling is None or length <= ceiling):
            selected = tier
        if ceiling is not None:
            previous = ceiling
    if selected is None:
        raise BillingError('missing_price')
    return selected


PROJECTION_FIELDS = ('id', 'tenant_id', 'event_id', 'config_id', 'channel_id', 'invocation_id',
                     'model_name', 'created_at', 'started_at', 'source_service', 'metering_state', 'metering_detail',
                     'capability', 'status', 'input_tokens', 'output_tokens')


def started_at(row):
    return row['started_at'] or row['created_at']


def _meter(row, billing_type, terminal):
    """Project the same explicitly loaded usage fields for preview and settlement."""
    if any(key not in row for key in PROJECTION_FIELDS):
        raise BillingError('usage_missing')
    meta = row['metering_detail']
    if not isinstance(meta, dict) or meta.get('source') != 'platform' or meta.get('ledger_mode') != 'local':
        raise BillingError('ignored')
    if resolve_status(row['status'], terminal) == 'failed':
        raise BillingError('not_charged')
    if row['status'] not in CHARGEABLE and terminal not in CHARGEABLE:
        raise BillingError('review')
    if row['metering_state'] != 'ready':
        raise BillingError('review')
    receipt = meta.get('receipt')
    version = meta.get('cutover_version')
    if not isinstance(receipt, dict) or 'reason' in receipt or type(version) is not int:
        raise BillingError('usage_missing')
    capability = row['capability']
    kind = 'usage' if capability == 'llm' else capability
    if capability in ('image', 'video'):
        kind = 'per_call'
    elif capability == 'llm' and billing_type == 'omni':
        kind = 'omni'
    if kind != billing_type:
        raise BillingError('missing_price')
    if kind in ('usage', 'embedding', 'rerank'):
        unit = 'token'
        dimensions = {'input_tokens': 'input'}
        if kind == 'usage':
            dimensions['output_tokens'] = 'output'
        quantities = {name: row[name] for name in dimensions}
    elif kind in ('per_call', 'asr'):
        # A successful request alone proves neither the output count nor its duration.
        unit = receipt.get('unit')
        allowed = {'asr': ('second',), 'image': ('image', 'call'), 'video': ('second', 'call')}
        allowed['per_call'] = ('call',)
        if unit not in allowed.get(capability, ()) or receipt.get('spec') is not None:
            raise BillingError('review')
        dimensions = {'quantity': 'audio_input' if kind == 'asr' else 'per_call'}
        quantity = receipt.get('quantity')
        if unit == 'second' and isinstance(quantity, str):
            quantity = _decimal(quantity)
        if unit == 'call' and (type(quantity) is not int or quantity != 1):
            raise BillingError('usage_missing')
        if unit == 'image' and (type(quantity) is not int or quantity <= 0):
            raise BillingError('usage_missing')
        quantities = {'quantity': quantity}
    elif kind == 'omni':
        unit = 'token'
        # Only explicit, disjoint meter readings are usable, never split aggregate tokens by guesswork.
        keys = OMNI_KEYS
        dimensions = {key: key for key in keys}
        quantities = {key: receipt.get(key) for key in keys}
        if any(type(n) is not int or n < 0 for n in quantities.values()):
            raise BillingError('usage_missing')
        if (receipt.get('unit') != unit or sum(quantities[k] for k in OMNI_INPUT_KEYS) != row['input_tokens']
                or sum(quantities[k] for k in OMNI_OUTPUT_KEYS) != row['output_tokens']):
            raise BillingError('review')
    elif kind == 'tts':
        unit = receipt.get('unit')
        if unit not in ('second', 'minute', 'token', 'character'):
            raise BillingError('review')
        dimensions = {'quantity': 'input'}
        quantities = {'quantity': receipt.get('quantity')}
    else:
        raise BillingError('review')
    if any(not (type(n) is int or (unit == 'second' and isinstance(n, Decimal))) or n < 0
           for n in quantities.values()):
        raise BillingError('usage_missing')
    return unit, dimensions, quantities


def _usage_cache_read(quantities, receipt):
    total_input = quantities.get('input_tokens')
    cached = receipt.get('cached_tokens', 0)
    if (
        type(total_input) is not int
        or type(cached) is not int
        or cached < 0
        or cached > total_input
    ):
        raise BillingError('usage_missing')
    return (
        {
            'input_tokens': total_input - cached,
            'output_tokens': quantities['output_tokens'],
            'cache_read_tokens': cached,
        },
        {
            'input_tokens': 'input',
            'output_tokens': 'output',
            'cache_read_tokens': 'cache_read',
        },
    )


def _project(row, price, terminal):
    if price is None or price.finalized_at is None or not isinstance(price.sale_prices, dict):
        raise BillingError('missing_price')
    if not isinstance(price.unit_bases, dict):
        raise BillingError('missing_price')
    kind = price.billing_type
    unit, dimensions, quantities = _meter(row, kind, terminal)
    meta = row['metering_detail']
    version = meta['cutover_version']
    sale = price.sale_prices
    if kind in ('asr', 'per_call') and sale.get('variants'):
        raise BillingError('review')
    if sale.get('tiers') and 'input_tokens' not in quantities:
        raise BillingError('review')
    selected = _tier(sale, quantities.get('input_tokens'))
    if kind == 'usage' and isinstance(selected, dict) and 'cache_read' in selected:
        quantities, dimensions = _usage_cache_read(quantities, meta['receipt'])
    # Cache write counters are not reported by upstream; cache_write_* sale keys
    # stay display-only and legacy price versions may still carry them.
    rates = {}
    for name, key in dimensions.items():
        sale_key = key
        # embedding/rerank metering may price the same input via batch_input.
        if key not in selected and key == 'input' and 'batch_input' in selected:
            sale_key = 'batch_input'
        basis = price.unit_bases.get(key) or (
            price.unit_bases.get(sale_key) if sale_key != key else None
        )
        if (not isinstance(basis, dict) or basis.get('unit') != unit or sale_key not in selected
                or type(basis.get('unit_size')) is not int or basis['unit_size'] < 1):
            raise BillingError('missing_price')
        rates[name] = Rate(unit, basis['unit_size'], _decimal(selected[sale_key]))
    status = resolve_status(row['status'], terminal)
    usage = Usage(row['id'], row['tenant_id'], row['event_id'], row['config_id'], row['channel_id'],
                  price.model_base_id, price.id, row['model_name'], kind, started_at(row), version,
                  meta['source'], meta['ledger_mode'], row['metering_state'], status, True,
                  quantities, dict.fromkeys(quantities, unit), row['invocation_id'], row['source_service'])
    return snapshot(usage, Quote(price.id, price.model_base_id, kind, price.currency, rates, price.effective_at))


def price_version_uuid(value: object) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except (ValueError, TypeError):
        return None


async def preview_page(db: AsyncSession, after_id: int = 0, limit: int = 100) -> list[Preview]:
    """Caller owns the session. Return one result per raw ID, including skipped attempts."""
    if not 0 <= after_id < 2**63 or not 1 <= limit <= 200:
        raise ValueError('Invalid preview window')
    rows = await ready_page(db, after_id, limit)
    versions, pending = {}, set()
    for row in rows:
        if (version := price_version_uuid(row['price_version_id'])) is not None:
            versions[row['id']] = version
        if row['call_status'] is None and row['invocation_id']:
            pending.add(row['invocation_id'])
    terminals = {}
    if pending:
        result = await db.execute(select(Record.tenant_id, Record.invocation_id, Record.call_status).where(
            Record.invocation_id.in_(pending), Record.call_status.is_not(None), Record.call_completed_at.is_not(None)))
        terminals = {(tenant, invocation): status for tenant, invocation, status in result}
    prices = {}
    if versions:
        result = await db.execute(select(Price.id, Price.model_base_id, Price.billing_type, Price.currency,
            Price.sale_prices, Price.unit_bases, Price.effective_at, Price.finalized_at).where(
            Price.id.in_(set(versions.values()))))
        prices = {p.id: p for p in result}
    previews = []
    for row in rows:
        uid = row['id']
        terminal = row['call_status'] if row['call_completed_at'] else None
        if row['call_status'] is None:
            terminal = terminals.get((row['tenant_id'], row['invocation_id']))
        try:
            detail = _project(row, prices.get(versions.get(uid)), terminal)
        except BillingError as exc:
            previews.append(Preview(uid, reason=exc.reason))
        else:
            previews.append(Preview(uid, detail=detail))
    return previews
