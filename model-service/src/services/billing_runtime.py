"""Tenant-scoped platform settlement. No unversioned records are backfilled."""
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import String, case, cast, or_, select, text, true
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased, load_only

from ..models.billing import ModelBillingDetail as Detail
from ..models.billing import ModelBillingException as Issue
from ..models.model_supply import ModelPriceVersion as Price
from ..models.model_usage_record import ModelUsageRecord as Record
from ..utils.datetime_utils import utcnow_naive
from .billing import BillingError, Quote, Rate, Usage, _decimal, resolve_status
from .billing_reader import (
    PROJECTION_FIELDS,
    _meter,
    _project,
    _usage_cache_read,
    price_version_uuid,
)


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
    status = resolve_status(row.status, terminal)
    denied = status == 'failed'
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
        except (KeyError, TypeError, ValueError, AttributeError, IndexError):
            problem = 'snapshot_conflict'
    return _Claim(row.id, row.tenant_id, row.event_id, row.config_id, row.channel_id,
                  price.model_base_id if price else None, _version(row), row.model_name,
                  kind, getattr(row, 'started_at', None) or row.created_at,
                  meta.get('cutover_version'), 'platform', 'local',
                  'ready', status, not denied, quantities, units,
                  row.invocation_id, row.source_service, quote=quote, problem=problem)


def _resume(row, terminal, detail):
    # Rebuild the original quote, never reprice an unconfirmed transaction.
    # _prepare verifies the full reconstructed snapshot before replaying it.
    try:
        evidence = detail.usage_details
        if (row.tenant_id != detail.tenant_id or row.event_id != detail.event_id
                or detail.currency != 'CNY' or not detail.price_version_id
                or detail.price_version_id != _version(row) or not isinstance(evidence, dict)
                or not isinstance(detail.unit_prices, dict)):
            raise ValueError('inconsistent pending charge')
        fields = {name: getattr(row, name) for name in PROJECTION_FIELDS}
        unit, dimensions, measured = _meter(fields, detail.billing_type, terminal)
        if detail.billing_type == 'usage' and 'cache_read_tokens' in detail.unit_prices:
            receipt = fields['metering_detail'].get('receipt') or {}
            measured, dimensions = _usage_cache_read(measured, receipt)
        if set(detail.unit_prices) != set(dimensions):
            raise ValueError('changed dimensions')
        model_id = UUID(evidence['model_base_id'])
        rates, quantities = {}, {}
        for key, rate in detail.unit_prices.items():
            if (not isinstance(rate, dict) or rate['unit'] != unit or type(rate['base']) is not int
                    or not 0 < rate['base'] < 2**63 or not isinstance(rate['price'], str)
                    or not isinstance(evidence[key], str) or _decimal(evidence[key]) != measured[key]):
                raise ValueError('changed usage or invalid frozen rate')
            rates[key] = Rate(unit, rate['base'], _decimal(rate['price']))
            quantities[key] = evidence[key]
    except (BillingError, KeyError, TypeError, AttributeError, ValueError, ArithmeticError):
        return replace(_adapt(row, None, terminal), status='review', problem='snapshot_conflict')
    quote = Quote(detail.price_version_id, model_id, detail.billing_type, detail.currency, rates,
                  getattr(row, 'started_at', None) or row.created_at)
    status = resolve_status(row.status, terminal)
    return _Claim(row.id, row.tenant_id, row.event_id, row.config_id, row.channel_id,
                  model_id, _version(row), row.model_name, detail.billing_type,
                  getattr(row, 'started_at', None) or row.created_at,
                  row.metering_detail.get('cutover_version'), 'platform', 'local', 'ready', status,
                  status != 'failed', quantities, {k: v.unit for k, v in rates.items()},
                  row.invocation_id, row.source_service, quote=quote)


def _scope(states=('ready', 'review'), *, claim=False):
    meta = Record.metering_detail
    # Fixed predicates let generic plans prove eligibility for ix_usage_unsettled_tenant.
    eligibility = (text("model_usage_records.metering_state IN ('ready', 'review') "
                        "AND model_usage_records.metering_detail ->> 'settled_at' IS NULL"),) if claim else (
        Record.metering_state.in_(states), meta['settled_at'].as_string().is_(None))
    return (*eligibility,
            cast(meta['billing_version'], String) == '1',
            meta['source'].as_string() == 'platform', meta['ledger_mode'].as_string() == 'local')


class BillingLeases:
    """Short row locks fence ownership; no transaction spans a deduction request."""
    ttl = timedelta(seconds=30)

    def __init__(self, sessions, *, max_call_seconds=1800):
        self.sessions = sessions
        self.fallback_age = timedelta(seconds=max(1800, max_call_seconds))

    async def scan_overdue(self, limit: int, *, max_retries=5, grace=timedelta(minutes=15)) -> int:
        """Flag stale attempts, including completed batches without a logical outcome.

        Do not infer failure, modify the receipt or dispatch inference. Late terminal
        evidence can still arrive; normal confirmation closes the open issue.
        """
        if not 1 <= limit <= 100 or grace <= timedelta(0) or max_retries < 0:
            raise ValueError('invalid overdue scan')
        terminal = aliased(Record)
        has_terminal = select(terminal.id).where(
            terminal.tenant_id == Record.tenant_id, terminal.invocation_id == Record.invocation_id,
            terminal.call_status.is_not(None), terminal.call_completed_at.is_not(None)).exists()
        now = utcnow_naive()
        stale = (*_scope(('pending', 'ready', 'review')), Record.created_at < now - grace,
                 or_(Record.metering_state == 'pending', ~has_terminal))
        # Filter before LIMIT so a cooling-down issue cannot starve later records.
        cutoff = case(*[(Issue.retry_count == n, now - timedelta(seconds=2 ** n))
                        for n in range(8)], else_=now - timedelta(seconds=256))
        retries = (select(Issue).join(Record, Record.id == Issue.usage_record_id)
                   .where(*stale, Issue.reason == 'missing_terminal', Issue.status.in_(['open', 'retrying']),
                          Issue.tenant_id == Record.tenant_id, Issue.event_id == Record.event_id,
                          # Cap bookkeeping, not recovery: _claim still checks for a late terminal.
                          Issue.retry_count < max_retries, Issue.updated_at <= cutoff)
                   .order_by(Issue.updated_at, Issue.id).limit(limit)
                   .with_for_update(of=(Record, Issue), skip_locked=True))
        query = (select(Record.id, Record.tenant_id, Record.event_id)
                 .where(*stale,
                        ~select(Issue.id).where(Issue.usage_record_id == Record.id,
                                                Issue.status != 'resolved').exists())
                 .order_by(Record.created_at, Record.id).limit(limit)
                 .with_for_update(of=Record, skip_locked=True))
        async with self.sessions.begin() as db:
            if hasattr(db, 'get_bind') and db.get_bind().dialect.name == 'postgresql':
                from ..repositories.model_usage_repository import reclaim_unsent
                await reclaim_unsent(db, limit)
            due = (await db.scalars(retries)).all()
            for issue in due:
                issue.retry_count += 1
                issue.updated_at = now
                issue.status = 'retrying'
                if issue.retry_count == max_retries:
                    logging.getLogger(__name__).error('Billing missing terminal usage=%s', issue.usage_record_id)
            rows = (await db.execute(query)).all()
            if not rows:
                return len(due)
            inserted = await db.execute(insert(Issue).values([
                dict(usage_record_id=row.id, tenant_id=row.tenant_id, event_id=row.event_id,
                     reason='missing_terminal', last_error='missing_terminal', updated_at=now,
                     status='open')
                for row in rows]).on_conflict_do_nothing().returning(Issue.id))
            created = len(inserted.all())
            if max_retries == 0 and created:
                logging.getLogger(__name__).error('Billing missing terminal count=%s retries disabled', created)
            return len(due) + created

    async def claim(self, owner: str, limit: int) -> list[Usage]:
        return await self._claim(owner, limit, pending=False)

    async def claim_pending(self, owner: str, limit: int) -> list[Usage]:
        return await self._claim(owner, limit, pending=True)

    async def claim_events(self, owner, invocations, limit=200):
        return await self._claim(owner, limit, pending=False, invocations=invocations)

    async def claim_fallback(self, owner: str, limit: int, *, max_retries: int = 5) -> list[Usage]:
        """Only reconcile independent, non-stream attempts. Never synthesize a call result."""
        if not owner or not 1 <= limit <= 100 or max_retries < 0:
            raise ValueError('invalid fallback claim')
        now = utcnow_naive()
        cutoff = now - self.fallback_age
        sibling, other = aliased(Record), aliased(Issue)
        expires = Record.metering_detail['lease_until'].as_string()
        # Drive the scan from unresolved issues, not the historical usage table.
        # Any sibling (including pending, another batch or a late terminal) rules out inference.
        related = select(sibling.id).where(
            sibling.tenant_id == Record.tenant_id, sibling.invocation_id == Record.invocation_id,
            sibling.id != Record.id).exists()
        blocked = select(other.id).where(other.usage_record_id == Record.id, other.id != Issue.id,
            other.status != 'resolved', or_(other.tenant_id != Record.tenant_id,
            other.event_id != Record.event_id, other.status == 'manual', Detail.id.is_(None),
            other.reason.not_in(['deduct_failed', 'ledger_config', 'batch_unconfirmed', 'invalid_receipt']),
            other.updated_at > now - timedelta(seconds=256))).correlate(Record, Issue, Detail).exists()
        query = (select(Record, Issue, Detail).select_from(Issue)
                 .join(Record, Record.id == Issue.usage_record_id)
                 .outerjoin(Detail, Detail.usage_record_id == Record.id)
                 .where(Issue.reason == 'missing_terminal', Issue.status.in_(['open', 'retrying']),
                        Issue.retry_count >= max_retries, Issue.tenant_id == Record.tenant_id,
                        Issue.event_id == Record.event_id, Record.created_at < cutoff,
                        Record.invocation_id.is_not(None), Record.call_status.is_(None),
                        Record.call_completed_at.is_(None), Record.stream.is_(False),
                        Record.attempts == 1, Record.batch_index == 1, *_scope(),
                        or_(expires.is_(None), expires <= now.isoformat()),
                        or_(Detail.id.is_(None), Detail.status == 'pending'),
                        or_(Issue.last_error != 'fallback_quarantined', Issue.last_error.is_(None),
                            Issue.updated_at < now - timedelta(minutes=30)),
                        ~blocked, ~related)
                 .order_by(Issue.updated_at, Issue.id).limit(limit)
                 .with_for_update(of=(Record, Issue), skip_locked=True))
        async with self.sessions.begin() as db:
            rows = (await db.execute(query)).all()
            versions = {_version(r) for r, _, d in rows if d is None and r.status == 'ok'} - {None}
            prices = {p.id: p for p in await db.scalars(select(Price).where(Price.id.in_(versions)))} if versions else {}
            result = []
            for row, issue, detail in rows:
                meta = row.metering_detail
                receipt = meta.get('receipt')
                item = None
                if (row.status == 'ok' and row.metering_state == 'ready' and not row.error_type
                        and isinstance(receipt, dict) and 'reason' not in receipt
                        and type(meta.get('cutover_version')) is int and meta['cutover_version'] > 0):
                    item = (_resume(row, None, detail) if detail is not None
                            else _adapt(row, prices.get(_version(row)), None))
                elif (row.status == 'failed' and detail is None and isinstance(receipt, dict)
                      and receipt.get('reason') == 'not_sent' and meta.get('dispatch_state') == 'unsent'
                      and row.input_tokens is None and row.output_tokens is None and row.images_count is None):
                    item = _adapt(row, None, None)
                if item is None or item.problem:
                    if issue.last_error != 'fallback_quarantined':
                        logging.getLogger(__name__).error('Billing fallback quarantined usage=%s reason=%s',
                            row.id, item.problem if item else 'insufficient_evidence')
                    issue.last_error = 'fallback_quarantined'
                    issue.updated_at = now
                    continue
                row.metering_detail = dict(meta, lease_owner=owner, lease_until=(utcnow_naive() + self.ttl).isoformat(),
                                           fallback_basis='status_ok' if row.status == 'ok' else 'not_sent')
                result.append(item)
            return result

    async def _claim(self, owner: str, limit: int, *, pending: bool, invocations=None) -> list[Usage]:
        if not owner or not 1 <= limit <= 200:
            raise ValueError('invalid billing claim')
        terminal = aliased(Record)
        expires = Record.metering_detail['lease_until'].as_string()
        now = utcnow_naive()
        cutoff = case(*[(Issue.retry_count == n, now - timedelta(seconds=2 ** n))
                        for n in range(8)], else_=now - timedelta(seconds=256))
        # A manual hold always requires explicit resolution.
        recoverable = ['missing_terminal', 'price_unavailable', 'missing_price']
        if pending:
            recoverable.extend(['deduct_failed', 'ledger_config', 'batch_unconfirmed', 'invalid_receipt'])
        blocked = select(Issue.id).where(Issue.usage_record_id == Record.id,
            Issue.status != 'resolved', or_(Issue.tenant_id != Record.tenant_id, Issue.event_id != Record.event_id,
                Issue.status == 'manual', Issue.reason.not_in(recoverable),
                (Issue.reason != 'missing_terminal') & (Issue.updated_at > cutoff)))
        # Keep one outcome per attempt even on databases missing the unique index.
        outcome = (select(terminal.call_status).where(
            terminal.tenant_id == Record.tenant_id, terminal.invocation_id == Record.invocation_id,
            terminal.call_status.is_not(None), terminal.call_completed_at.is_not(None),
        ).correlate(Record).limit(1).lateral())
        query = (select(Record, outcome.c.call_status)
                 .options(load_only(*(getattr(Record, name) for name in PROJECTION_FIELDS),
                                    Record.price_version_id, raiseload=True))
                 .join_from(Record, outcome, true())
                 .where(*_scope(claim=True), or_(expires.is_(None), expires <= utcnow_naive().isoformat()),
                        ~blocked.exists())
                 .limit(limit).with_for_update(of=Record, skip_locked=True))
        if invocations is not None:
            query = query.where(Record.invocation_id.in_(invocations))
        if pending:
            query = (query.join(Detail, Detail.usage_record_id == Record.id)
                     .where(Detail.status == 'pending').add_columns(Detail)
                     .options(load_only(Detail.tenant_id, Detail.event_id, Detail.currency,
                                        Detail.price_version_id, Detail.billing_type, Detail.usage_details,
                                        Detail.unit_prices, raiseload=True))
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
        return self._apply(row, owner, settle)

    async def renew_remaining(self, ids, owner):
        # A fresh session per heartbeat. Completed or reclaimed rows no longer match.
        async with self.sessions.begin() as db:
            rows = await db.scalars(select(Record).where(*_scope(), Record.id.in_(ids),
                Record.metering_detail['lease_owner'].as_string() == owner)
                .order_by(Record.id).with_for_update(skip_locked=True))
            for row in rows:
                self._apply(row, owner, False)

    async def fence_batch(self, db, usages, owner, *, settle):
        by_id = {u.usage_record_id: u for u in usages}
        rows = (await db.scalars(select(Record).where(*_scope(), Record.id.in_(by_id.keys()),
            Record.metering_detail['lease_owner'].as_string() == owner)
            .order_by(Record.id).with_for_update())).all()
        if len(rows) != len(usages):
            return False
        for row in rows:
            u = by_id[row.id]
            if ((row.tenant_id, row.event_id, row.invocation_id) != (u.tenant_id, u.event_id, u.invocation_id)
                    or not self._apply(row, owner, settle)):
                return False
        return True

    def _apply(self, row, owner, settle):
        now = utcnow_naive()
        if not row or not isinstance(row.metering_detail, dict) or row.metering_detail.get('lease_owner') != owner:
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

    async def unsettled(self, invocations):
        async with self.sessions() as db:
            stmt = select(Record.invocation_id).distinct().where(
                *_scope(('pending', 'ready', 'review')), Record.invocation_id.in_(invocations),
                ~select(Issue.id).where(Issue.usage_record_id == Record.id, Issue.status == 'manual').exists())
            return set((await db.scalars(stmt)).all())
