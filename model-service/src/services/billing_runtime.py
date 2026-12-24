"""Tenant-scoped platform settlement. No unversioned records are backfilled."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import String, cast, or_, select
from sqlalchemy.orm import aliased

from ..models.billing import ModelBillingException as Issue
from ..models.model_supply import ModelPriceVersion as Price
from ..models.model_usage_record import ModelUsageRecord as Record
from ..utils.datetime_utils import utcnow_naive
from .billing import BillingError, Quote, Rate, Usage
from .billing_reader import PROJECTION_FIELDS, _project


@dataclass(frozen=True)
class _Claim(Usage):
    quote: Quote | None = None
    problem: str | None = None


async def locked_quote(usage: _Claim) -> Quote:
    # The locked versions were read in one query when claiming this batch.
    if usage.problem or not usage.quote:
        raise BillingError(usage.problem or 'missing_price')
    return usage.quote


def _version(row):
    try:
        return UUID(str(row.price_version_id))
    except ValueError:
        return None


def _adapt(row, price, terminal):
    meta = row.metering_detail if isinstance(row.metering_detail, dict) else {}
    kind = 'usage' if row.capability == 'llm' else row.capability
    denied = row.status == 'failed' or terminal == 'failed'
    quote = problem = None
    quantities, units = {}, {}
    if not denied:
        try:
            if row.metering_state != 'ready':
                raise BillingError('review')
            # Reuse preview's terminal, tier, dimension and receipt validation.
            fields = {name: getattr(row, name) for name in PROJECTION_FIELDS}
            detail = _project(fields, price, terminal)
            rates = {name: Rate(r['unit'], r['base'], Decimal(r['price']))
                     for name, r in detail['unit_prices'].items()}
            quantities = {k: detail['usage_details'][k] for k in rates}
            units = {k: v.unit for k, v in rates.items()}
            quote = Quote(price.id, price.model_base_id, kind, price.currency, rates, price.effective_at)
        except BillingError as exc:
            problem = exc.reason
    return _Claim(row.id, row.tenant_id, row.event_id, row.config_id, row.channel_id,
                  price.model_base_id if price else None, _version(row), row.model_name,
                  kind, row.created_at, meta.get('cutover_version'), 'platform', 'local',
                  'ready', 'failed' if denied else terminal, not denied, quantities, units,
                  row.invocation_id, row.source_service, quote=quote, problem=problem)


def _scope():
    meta = Record.metering_detail
    return (Record.metering_state.in_(['ready', 'review']),
            cast(meta['billing_version'], String) == '1',
            meta['source'].as_string() == 'platform', meta['ledger_mode'].as_string() == 'local',
            meta['settled_at'].as_string().is_(None))


class BillingLeases:
    """Short row locks fence ownership; no transaction spans a deduction request."""
    ttl = timedelta(seconds=30)

    def __init__(self, sessions):
        self.sessions = sessions

    async def claim(self, owner: str, limit: int) -> list[Usage]:
        if not owner or not 1 <= limit <= 100:
            raise ValueError('invalid billing claim')
        terminal = aliased(Record)
        expires = Record.metering_detail['lease_until'].as_string()
        query = (select(Record, terminal.call_status)
                 .join(terminal, (terminal.tenant_id == Record.tenant_id)
                       & (terminal.invocation_id == Record.invocation_id)
                       & terminal.call_status.is_not(None) & terminal.call_completed_at.is_not(None))
                 .where(*_scope(), or_(expires.is_(None), expires <= utcnow_naive().isoformat()),
                        ~select(Issue.id).where(Issue.usage_record_id == Record.id,
                                                Issue.status == 'manual').exists())
                 .order_by(Record.id).limit(limit).with_for_update(of=Record, skip_locked=True))
        async with self.sessions.begin() as db:
            rows = (await db.execute(query)).all()
            versions = {v for row, _ in rows if (v := _version(row)) is not None}
            prices = {p.id: p for p in await db.scalars(select(Price).where(Price.id.in_(versions)))} if versions else {}
            result = []
            for row, outcome in rows:
                if not isinstance(row.metering_detail, dict) or type(row.metering_detail.get('billing_version')) is not int:
                    continue
                item = _adapt(row, prices.get(_version(row)), outcome)
                row.metering_detail = dict(row.metering_detail, lease_owner=owner,
                                           lease_until=(utcnow_naive() + self.ttl).isoformat())
                result.append(item)
            return result

    async def _update(self, db, usage, owner, *, settle):
        row = await db.scalar(select(Record).where(
            *_scope(), Record.id == usage.usage_record_id, Record.tenant_id == usage.tenant_id,
            Record.event_id == usage.event_id, Record.invocation_id == usage.invocation_id,
            Record.metering_detail['lease_owner'].as_string() == owner).with_for_update())
        now = utcnow_naive()
        if not row or not isinstance(row.metering_detail, dict):
            return False
        raw = row.metering_detail.get('lease_until')
        try:
            expiry = datetime.fromisoformat(raw)
        except (ValueError, TypeError):
            return False
        if expiry.tzinfo is not None or expiry.isoformat() != raw or expiry <= now:
            return False
        meta = row.metering_detail.copy()
        if settle:
            meta.pop('lease_owner')
            meta.pop('lease_until')
            meta['settled_at'] = now.isoformat()
        else:
            meta['lease_until'] = (now + self.ttl).isoformat()
        row.metering_detail = meta
        return True

    async def renew(self, usage: Usage, owner: str) -> bool:
        async with self.sessions.begin() as db:
            return await self._update(db, usage, owner, settle=False)

    async def mark_settled(self, session, usage: Usage, owner: str) -> bool:
        return await self._update(session, usage, owner, settle=True)
