"""Injected worker entry point. No background billing until the usage and pricing adapters exist."""
import asyncio
import logging
import traceback
from time import perf_counter
from datetime import timedelta
from functools import partial
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.billing import ModelBillingDetail as Detail, ModelBillingException as Issue
from ..utils.datetime_utils import to_timestamp_ms, utcnow_naive
from .billing import BillingError, Usage, eligible, snapshot

logger = logging.getLogger(__name__)

# Unknown failures require review. Never abandon a potentially completed debit.
_LIMITED = frozenset({'price_unavailable', 'missing_price', 'ledger_config'})
_RETRYABLE = _LIMITED | {'deduct_failed', 'batch_unconfirmed', 'invalid_receipt'}


def _scan_failure(lane, exc, started):
    # Never stringify DBAPI exceptions: SQLAlchemy includes SQL and bound values.
    driver = getattr(exc, 'orig', None) or exc
    cause = driver.__cause__ or driver
    code = getattr(driver, 'sqlstate', None) or getattr(driver, 'pgcode', None)
    reason = {'57014': 'query_canceled', '40P01': 'deadlock', '55P03': 'lock_unavailable',
              '40001': 'serialization_failure', '08006': 'connection_failure'}.get(code, 'unknown')
    frames = '>'.join(f'{f.name}:{f.lineno}' for f in traceback.extract_tb(exc.__traceback__))
    return (f'{lane}:{type(exc).__name__} driver={type(cause).__name__} sqlstate={code or "-"} '
            f'reason={reason} duration_ms={(perf_counter() - started) * 1000:.1f} stack={frames}')


class Leases(Protocol):
    """Adapter for the shared usage repository. Every operation must fence by current lease owner."""
    ttl: timedelta
    async def renew_remaining(self, ids: list[int], owner: str) -> None: ...
    async def fence_batch(self, db: AsyncSession, usages: list[Usage], owner: str, *, settle: bool) -> bool: ...
    async def claim_events(self, owner: str, invocations: set[UUID], limit: int = 200) -> list[Usage]: ...
    async def unsettled(self, invocations: set[UUID]) -> set[UUID]: ...
    async def scan_overdue(self, limit: int, *, max_retries: int) -> int: ...
    async def claim_pending(self, owner: str, limit: int) -> list[Usage]: ...
    async def claim(self, owner: str, limit: int) -> list[Usage]: ...
    async def renew(self, usage: Usage, owner: str) -> bool: ...
    async def mark_settled(self, session: AsyncSession, usage: Usage, owner: str) -> bool: ...


def validate_leases(leases: Leases, *, stream=False, batch=False) -> None:
    methods = ['claim', 'claim_pending', 'scan_overdue', 'renew', 'mark_settled']
    if stream:
        methods.extend(('claim_events', 'unsettled'))
    if batch:
        ttl = getattr(leases, 'ttl', None)
        if not isinstance(ttl, timedelta) or ttl <= timedelta(0):
            raise ValueError('Billing lease ttl must be a positive timedelta')
        methods.extend(('renew_remaining', 'fence_batch'))
    for name in methods:
        if not callable(getattr(leases, name, None)):
            raise ValueError(f'Missing billing lease method: {name}')


class LostLease(Exception):
    pass


class BillingWorker:
    def __init__(self, sessions, leases: Leases, locked_quote, *, deduct, max_retries=5, stream=None):
        self.stream = stream
        if leases is None or not callable(locked_quote) or not callable(deduct) or max_retries < 0:
            raise ValueError('billing adapters or retry policy missing')
        self.batch = callable(getattr(deduct, 'batch', None))
        validate_leases(leases, stream=stream is not None, batch=self.batch)
        if stream is not None:
            for name in ('read', 'ack'):
                if not callable(getattr(stream, name, None)):
                    raise ValueError(f'Missing billing stream method: {name}')
        self.sessions, self.leases, self.price = sessions, leases, locked_quote
        self.deduct, self.max_retries = deduct, max_retries

    async def _renew(self, u, owner):
        if not await self.leases.renew(u, owner):
            raise LostLease

    async def _prepare(self, u, values):
        async with self.sessions.begin() as db:
            await db.execute(insert(Detail).values(**values).on_conflict_do_nothing(
                index_elements=[Detail.usage_record_id]))
            detail = await db.scalar(select(Detail).where(Detail.usage_record_id == u.usage_record_id))
            if detail is None or any(getattr(detail, k) != v for k, v in values.items()):
                raise BillingError('snapshot_conflict')
            return detail.id, detail.status, detail.ledger_entry_id

    async def _confirm(self, u, owner, detail_id=None, entry_id=None):
        async with self.sessions.begin() as db:
            if not await self.leases.mark_settled(db, u, owner):
                raise LostLease
            row = await db.scalar(select(Detail).where(Detail.usage_record_id == u.usage_record_id)
                                  .with_for_update())
            if row is not None:
                if (row.id != detail_id or row.tenant_id != u.tenant_id or row.status == 'failed'
                        or (row.amount > 0) != (entry_id is not None)
                        or row.ledger_entry_id not in (None, entry_id)):
                    raise BillingError('snapshot_conflict')
                row.ledger_entry_id, row.status = entry_id, 'billed'
            elif detail_id is not None:
                raise BillingError('snapshot_conflict')
            await db.execute(update(Issue).where(Issue.tenant_id == u.tenant_id,
                Issue.usage_record_id == u.usage_record_id, Issue.status.in_(['open', 'retrying']))
                .values(status='resolved'))

    async def _record(self, u, owner, reason):
        # A stale network reply must not reopen another owner's settled charge.
        if not await self.leases.renew(u, owner):
            return 'lost_lease'
        manual = reason not in _RETRYABLE
        async with self.sessions.begin() as db:
            # Match _confirm's lock order: detail first, then issue.
            detail = await db.scalar(select(Detail).where(
                Detail.usage_record_id == u.usage_record_id).with_for_update())
            if detail is not None:
                if detail.tenant_id != u.tenant_id or detail.event_id != u.event_id:
                    raise BillingError('snapshot_conflict')
                if detail.status == 'billed' and reason != 'snapshot_conflict':
                    return 'billed'
            stmt = insert(Issue).values(usage_record_id=u.usage_record_id, reason=reason,
                tenant_id=u.tenant_id, event_id=u.event_id, last_error=reason,
                payload={'price_version_id': str(u.price_version_id)})
            await db.execute(stmt.on_conflict_do_nothing())
            issue = await db.scalar(select(Issue).where(Issue.usage_record_id == u.usage_record_id,
                Issue.reason == reason, Issue.status != 'resolved').with_for_update())
            if issue is None:
                # A concurrent resolver closed the issue between INSERT and SELECT.
                return 'resolved'
            if issue.tenant_id != u.tenant_id or issue.event_id != u.event_id:
                raise BillingError('snapshot_conflict')
            if issue.status == 'manual':
                return 'manual'
            issue.retry_count += 1
            exhausted = issue.retry_count > self.max_retries
            if (manual or (reason == 'missing_price' and not u.price_version_id)
                    or (exhausted and reason in _LIMITED)):
                issue.status = 'manual'
                logger.error('Billing requires review usage=%s reason=%s', u.usage_record_id, reason)
            elif issue.retry_count > 1 or issue.retry_count > self.max_retries:
                issue.status = 'retrying'
                if issue.retry_count == self.max_retries + 1:
                    logger.error('Billing slow recovery usage=%s reason=%s', u.usage_record_id, reason)
            if detail is not None and detail.status == 'pending':
                if reason in ('deduct_conflict', 'deduct_failed'):
                    detail.retry_count += 1
                if reason == 'deduct_conflict':
                    detail.status = 'failed'
            return issue.status

    async def process(self, u: Usage, owner: str):
        if not eligible(u):
            return 'ignored'
        try:
            await self._renew(u, owner)
            async with self.sessions() as db:
                issues = (await db.scalars(select(Issue).where(Issue.usage_record_id == u.usage_record_id,
                    Issue.status != 'resolved'))).all()
                if any(i.status == 'manual' or i.tenant_id != u.tenant_id or i.event_id != u.event_id for i in issues):
                    return 'manual'
                if any(i.updated_at + timedelta(seconds=2 ** min(i.retry_count, 8)) > utcnow_naive()
                       for i in issues if i.reason != 'missing_terminal'):
                    return 'deferred'
            if u.status == 'failed':
                # Confirmed failures retain usage evidence only, never a zero-price invoice.
                await self._confirm(u, owner)
                return 'not_charged'
            try:
                quote = await self.price(u)
            except BillingError:
                raise
            except LookupError as exc:
                raise BillingError('missing_price') from exc
            except Exception as exc:
                logger.warning('Price lookup unavailable usage=%s error=%s', u.usage_record_id, type(exc).__name__)
                raise BillingError('price_unavailable') from exc
            values = snapshot(u, quote)
            await self._renew(u, owner)
            detail_id, status, entry_id = await self._prepare(u, values)
            if status == 'failed':
                raise BillingError('deduct_conflict')
            if status == 'pending' and values['amount'] > 0:
                from .billing_client import (DeductionConflict, DeductionUnconfirmed,
                                             InvalidReceipt, LedgerConfigError)
                await self._renew(u, owner)
                payload = dict(tenant_id=str(u.tenant_id), usage_record_id=u.usage_record_id,
                    cutover_version=u.cutover_version, model_name=u.public_model_name,
                    billing_detail_id=str(detail_id), amount=format(values['amount'], 'f'),
                    occurred_at=to_timestamp_ms(u.started_at))
                try:
                    response = await self.deduct(payload)
                except DeductionConflict as exc:
                    raise BillingError('deduct_conflict') from exc
                except InvalidReceipt as exc:
                    raise BillingError('invalid_receipt') from exc
                except LedgerConfigError as exc:
                    raise BillingError('ledger_config') from exc
                except (DeductionUnconfirmed, TimeoutError, ConnectionError) as exc:
                    raise BillingError('deduct_failed') from exc
                except Exception as exc:
                    raise BillingError('invalid_deduction') from exc
                try:
                    entry_id = UUID(str(response['entry_id']))
                except (ValueError, TypeError, KeyError) as exc:
                    raise BillingError('invalid_receipt') from exc
            await self._confirm(u, owner, detail_id, entry_id)
            return 'billed'
        except LostLease:
            return 'lost_lease'
        except BillingError as exc:
            return await self._record(u, owner, exc.reason)

    async def run_once(self, limit: int = 20, *, count_claimed=False):
        if not 1 <= limit <= 100:
            raise ValueError('invalid billing batch size')
        # Use separate bounded scans: backlog in one lane must not bury the other two.
        total = claimed = 0
        failed = []
        started = perf_counter()
        try:
            total = claimed = await self.leases.scan_overdue(limit, max_retries=self.max_retries)
        except Exception as exc:
            failed.append(_scan_failure('scan_overdue', exc, started))
        lanes = [('claim_pending', self.leases.claim_pending), ('claim', self.leases.claim)]
        fallback = getattr(self.leases, 'claim_fallback', None)
        if callable(fallback):
            lanes.append(('claim_fallback', partial(fallback, max_retries=self.max_retries)))
        for lane, claim in lanes:
            started = perf_counter()
            try:
                received, progressed = await self._drain(claim, limit)
                claimed += received
                total += progressed
            except Exception as exc:
                failed.append(_scan_failure(lane, exc, started))
        if failed:
            logger.error('Billing scans failed: %s', ', '.join(failed))
            if not total:
                raise RuntimeError('Billing scans incomplete')
        # Catch-up scheduling uses queue depth, not successful settlements.
        return claimed if count_claimed else total

    async def _drain(self, claim, limit):
        owner = str(uuid4())
        rows = await claim(owner, limit)
        return len(rows), await self._process_rows(rows, owner)

    async def _process_rows(self, rows, owner):
        if rows and self.batch:
            from .billing_batch import settle_groups
            return await settle_groups(self, rows, owner)
        return await self._serial(rows, owner)

    async def _serial(self, rows, owner):
        progressed = failures = 0
        for usage in rows:
            try:
                result = await self.process(usage, owner)
                if result in ('billed', 'not_charged', 'open', 'retrying'):
                    progressed += 1
            except Exception as exc:
                failures += 1
                # A failed confirmation transaction leaves pending and unsettled for replay.
                logger.error('Billing transaction interrupted usage=%s error=%s', usage.usage_record_id,
                             type(exc).__name__)
        if failures and not progressed:
            raise RuntimeError('Billing transactions failed')
        return progressed

    async def consume_once(self, *, wait=False):
        if self.stream is None:
            raise RuntimeError('Billing stream is not configured')
        # Redis wakes blocked readers immediately on XADD, even for a single event.
        async with asyncio.timeout(3):
            messages = await self.stream.read(200, wait=wait)
        await self._consume(messages)

    async def _consume(self, messages):
        if not messages:
            return
        owner = str(uuid4())
        invocations = set(messages.values())
        rows = await self.leases.claim_events(owner, invocations)
        try:
            await self._process_rows(rows, owner)
        except Exception:
            try:
                await self._ack_confirmed(messages, invocations)
            except Exception as exc:
                logger.error('Billing recovery ACK failed error=%s', type(exc).__name__)
            raise
        await self._ack_confirmed(messages, invocations)

    async def _ack_confirmed(self, messages, invocations):
        # One invocation can span multiple rows and even multiple batches.
        pending = await self.leases.unsettled(invocations)
        confirmed = [key for key, inv in messages.items() if inv not in pending]
        if confirmed:
            await self.stream.ack(confirmed)
