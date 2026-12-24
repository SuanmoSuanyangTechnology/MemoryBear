"""Tenant-scoped platform settlement. No unversioned records are backfilled."""
from dataclasses import dataclass, replace
from uuid import UUID
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import String, cast, or_, select
from sqlalchemy.orm import aliased

from sqlalchemy.dialects.postgresql import insert

from ..models.billing import ModelBillingDetail as Detail, ModelBillingException as Issue
from ..models.model_supply import ModelPriceVersion as Price
from ..models.model_usage_record import ModelUsageRecord as Record
from ..utils.datetime_utils import utcnow_naive
from .billing import BillingError, Quote, Rate, Usage
from .billing_reader import PROJECTION_FIELDS, _project, price_version_uuid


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
    return price_version_uuid(row.price_version_id)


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
            kind = detail['billing_type']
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


def _resume(row, terminal, detail):
    # Rebuild the original quote, never reprice an unconfirmed transaction.
    # _prepare verifies the full reconstructed snapshot before replaying it.
    evidence = detail.usage_details
    try:
        if (row.status == 'failed' or row.metering_state != 'ready'
                or row.tenant_id != detail.tenant_id or row.event_id != detail.event_id
                or type(row.metering_detail.get('cutover_version')) is not int
                or terminal not in ('success', 'ok', 'fallback_succeeded', 'user_stopped')):
            raise ValueError('inconsistent pending charge')
        model_id = UUID(evidence['model_base_id'])
        rates = {k: Rate(v['unit'], v['base'], Decimal(v['price'])) for k, v in detail.unit_prices.items()}
        quantities = {k: evidence[k] for k in rates}
        for key in ('input_tokens', 'output_tokens'):
            if key in quantities and getattr(row, key) != Decimal(quantities[key]):
                raise ValueError('changed usage')
    except (KeyError, TypeError, AttributeError, ValueError, ArithmeticError):
        return replace(_adapt(row, None, terminal), status='review', problem='snapshot_conflict')
    quote = Quote(detail.price_version_id, model_id, detail.billing_type, detail.currency, rates, row.created_at)
    return _Claim(row.id, row.tenant_id, row.event_id, row.config_id, row.channel_id,
                  model_id, _version(row), row.model_name, detail.billing_type, row.created_at,
                  row.metering_detail.get('cutover_version'), 'platform', 'local', 'ready', terminal,
                  True, quantities, {k: v.unit for k, v in rates.items()}, row.invocation_id,
                  row.source_service, quote=quote)


def _scope(states=('ready', 'review')):
    meta = Record.metering_detail
    return (Record.metering_state.in_(states),
            cast(meta['billing_version'], String) == '1',
            meta['source'].as_string() == 'platform', meta['ledger_mode'].as_string() == 'local',
            meta['settled_at'].as_string().is_(None))


class BillingLeases:
    """Short row locks fence ownership; no transaction spans a deduction request."""
    ttl = timedelta(seconds=30)

    def __init__(self, sessions):
        self.sessions = sessions

    async def scan_overdue(self, limit: int, *, grace=timedelta(minutes=15)) -> int:
        """Flag stale attempts, including completed batches without a logical outcome.

        Do not infer failure, modify the receipt or dispatch inference. Late terminal
        evidence can still arrive; normal confirmation closes the open issue.
        """
        if not 1 <= limit <= 100 or grace <= timedelta(0):
            raise ValueError('invalid overdue scan')
        terminal = aliased(Record)
        has_terminal = select(terminal.id).where(
            terminal.tenant_id == Record.tenant_id, terminal.invocation_id == Record.invocation_id,
            terminal.call_status.is_not(None), terminal.call_completed_at.is_not(None)).exists()
        query = (select(Record.id, Record.tenant_id, Record.event_id)
                 .where(*_scope(('pending', 'ready', 'review')), Record.created_at < utcnow_naive() - grace,
                        or_(Record.metering_state == 'pending', ~has_terminal),
                        ~select(Issue.id).where(Issue.usage_record_id == Record.id,
                                                Issue.status != 'resolved').exists())
                 .order_by(Record.created_at, Record.id).limit(limit)
                 .with_for_update(of=Record, skip_locked=True))
        async with self.sessions.begin() as db:
            rows = (await db.execute(query)).all()
            if rows:
                await db.execute(insert(Issue).values([
                    dict(usage_record_id=row.id, tenant_id=row.tenant_id, event_id=row.event_id,
                         reason='missing_terminal', last_error='missing_terminal', status='open')
                    for row in rows]).on_conflict_do_nothing())
            return len(rows)

    async def claim(self, owner: str, limit: int) -> list[Usage]:
        return await self._claim(owner, limit, pending=False)

    async def claim_pending(self, owner: str, limit: int) -> list[Usage]:
        return await self._claim(owner, limit, pending=True)

    async def _claim(self, owner: str, limit: int, *, pending: bool) -> list[Usage]:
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
                 .limit(limit).with_for_update(of=Record, skip_locked=True))
        if pending:
            query = (query.join(Detail, Detail.usage_record_id == Record.id)
                     .where(Detail.status == 'pending').add_columns(Detail)
                     .order_by(Detail.updated_at, Detail.usage_record_id))
        else:
            query = query.where(~select(Detail.id).where(
                Detail.usage_record_id == Record.id).exists()).order_by(Record.id)
        async with self.sessions.begin() as db:
            rows = (await db.execute(query)).all()
            versions = set() if pending else {v for row, _ in rows if (v := _version(row)) is not None}
            prices = {p.id: p for p in await db.scalars(select(Price).where(Price.id.in_(versions)))} if versions else {}
            result = []
            for row, outcome, *details in rows:
                if not isinstance(row.metering_detail, dict) or type(row.metering_detail.get('billing_version')) is not int:
                    continue
                item = (_resume(row, outcome, details[0]) if pending
                        else _adapt(row, prices.get(_version(row)), outcome))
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
            meta.pop('lease_owner', None)
            meta.pop('lease_until', None)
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
