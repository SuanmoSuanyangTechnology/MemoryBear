"""Batch normal charges; isolate individual conflicts and exceptional rows."""
import asyncio
from collections import defaultdict
from uuid import UUID

from sqlalchemy import case, select, text, update
from sqlalchemy.dialects.postgresql import insert

from .billing_worker import Detail, Issue, LostLease, logger, to_timestamp_ms, utcnow_naive
from .billing import BillingError, eligible, snapshot
from .billing_client import DeductionConflict, DeductionUnconfirmed, InvalidReceipt, LedgerConfigError


async def settle_groups(worker, rows, owner):
    groups = defaultdict(list)
    for u in rows:
        if eligible(u):
            groups[u.tenant_id].append(u)
    # Keep one transaction owner per tenant; bound pool pressure across tenants.
    queue = iter(groups.values())
    remaining = {u.usage_record_id for group in groups.values() for u in group}
    failures = lost = 0

    async def heartbeat():
        while remaining:
            await asyncio.sleep(worker.leases.ttl.total_seconds() / 3)
            if remaining:
                await worker.leases.renew_remaining(list(remaining), owner)

    async def drain():
        nonlocal failures, lost
        count = 0
        for group in queue:
            group.sort(key=lambda u: u.usage_record_id)
            try:
                count += await _settle(worker, group, owner)
            except LostLease:
                lost += 1
            except Exception as exc:
                failures += 1
                logger.error('Batch interrupted tenant=%s error=%s', group[0].tenant_id, type(exc).__name__)
            finally:
                remaining.difference_update(u.usage_record_id for u in group)
        return count

    async with asyncio.TaskGroup() as tasks:
        pulse = tasks.create_task(heartbeat()) if len(remaining) > 1 else None
        lanes = [tasks.create_task(drain()) for _ in range(min(len(groups), 4))]
        try:
            total = sum(await asyncio.gather(*lanes))
        finally:
            if pulse:
                pulse.cancel()
    log = logger.warning if failures or lost else logger.info
    log('Billing batch claimed=%d progressed=%d groups=%d failed_groups=%d lost_lease_groups=%d',
        len(rows), total, len(groups), failures, lost)
    if failures and not total:
        raise RuntimeError('Billing groups failed')
    return total


async def _settle(worker, group, owner):
    ids = [u.usage_record_id for u in group]
    async with worker.sessions() as db:
        issues = (await db.scalars(select(Issue).where(
            Issue.usage_record_id.in_(ids), Issue.status != 'resolved'))).all()
        # Keep batch endpoint failures on the batch path even if only one retry remains.
        by_id = {u.usage_record_id: u for u in group}
        exceptional = set()
        for issue in issues:
            u = by_id[issue.usage_record_id]
            if (issue.tenant_id, issue.event_id) != (u.tenant_id, u.event_id):
                logger.error('Billing issue identity conflict usage=%s', u.usage_record_id)
                raise LostLease
            if issue.reason not in ('deduct_failed', 'ledger_config') or issue.status != 'retrying':
                exceptional.add(issue.usage_record_id)
    if len(group) == 1 and not any(issue.reason == 'ledger_config' for issue in issues):
        return await worker._serial(group, owner)
    normal, fallback, values = [], [], {}
    for u in group:
        if u.usage_record_id in exceptional or u.status == 'failed':
            fallback.append(u)
            continue
        try:
            detail = snapshot(u, await worker.price(u))
        except (BillingError, LookupError):
            fallback.append(u)
            continue
        if not detail['amount']:
            fallback.append(u)
            continue
        normal.append(u)
        values[u.usage_record_id] = detail
    count = 0
    if normal:
        try:
            count = await _post(worker, normal, values, owner)
        except (DeductionConflict, BillingError):
            # Only definitive rejections or local preflight errors permit immediate fallback.
            fallback.extend(normal)
    return count + (await worker._serial(fallback, owner) if fallback else 0)


async def _post(worker, usages, values, owner):
    tid = usages[0].tenant_id
    lookup = select(Detail).where(Detail.tenant_id == tid, Detail.usage_record_id.in_(list(values)))
    async with worker.sessions.begin() as db:
        if not await worker.leases.fence_batch(db, usages, owner, settle=False):
            raise LostLease
        # Token columns are optional across billing types; normalize the INSERT shape.
        inserts = [dict({'input_tokens': None, 'output_tokens': None}, **v) for v in values.values()]
        await db.execute(insert(Detail).values(inserts).on_conflict_do_nothing(index_elements=[Detail.usage_record_id]))
        details = {d.usage_record_id: d for d in (await db.scalars(lookup)).all()}
        payloads = []
        for u in usages:
            uid = u.usage_record_id
            d = details.get(uid)
            if (not d or d.status != 'pending' or d.ledger_entry_id is not None
                    or any(getattr(d, key) != val for key, val in values[uid].items())):
                raise BillingError('snapshot_conflict')
            payloads.append(dict(tenant_id=str(tid), usage_record_id=uid, billing_detail_id=str(d.id),
                                 cutover_version=u.cutover_version, model_name=u.public_model_name,
                                 amount=format(d.amount, 'f'), occurred_at=to_timestamp_ms(u.started_at)))
    # No SQL transaction or row lock is held across the network.
    try:
        receipts = await worker.deduct.batch(payloads)
        if len(receipts) != len(payloads):
            raise InvalidReceipt('Incomplete batch')
        if any(r['usage_record_id'] != u.usage_record_id for u, r in zip(usages, receipts)):
            raise InvalidReceipt('Mismatched batch')
        entries = {u.usage_record_id: UUID(str(r['entry_id'])) for u, r in zip(usages, receipts)}
        if len(set(entries.values())) != len(usages):
            raise InvalidReceipt('Repeated ledger entry')
    except DeductionConflict:
        raise
    except (DeductionUnconfirmed, TimeoutError, ConnectionError, InvalidReceipt, LedgerConfigError,
            TypeError, ValueError, KeyError) as exc:
        if isinstance(exc, (DeductionUnconfirmed, TimeoutError, ConnectionError)):
            reason = 'deduct_failed'
        elif isinstance(exc, LedgerConfigError):
            reason = 'ledger_config'
        else:
            reason = 'batch_unconfirmed'
        await _defer_batch(worker, usages, owner, payloads, reason)
        return 0
    async with worker.sessions.begin() as db:
        if not await worker.leases.fence_batch(db, usages, owner, settle=True):
            raise LostLease
        details = {d.usage_record_id: d for d in (await db.scalars(lookup.with_for_update())).all()}
        for item in payloads:
            uid = item['usage_record_id']
            d = details.get(uid)
            if (not d or str(d.id) != item['billing_detail_id'] or d.status != 'pending'
                    or d.ledger_entry_id is not None or any(getattr(d, k) != v for k, v in values[uid].items())):
                raise LostLease
            d.ledger_entry_id, d.status = entries[uid], 'billed'
        await db.execute(update(Issue).where(Issue.tenant_id == tid, Issue.usage_record_id.in_(list(values)),
                                            Issue.status.in_(['open', 'retrying'])).values(status='resolved'))
    return len(usages)


async def _defer_batch(worker, usages, owner, payloads, reason):
    """Persist one retry clock per usage. The claim scan filters due clocks before LIMIT."""
    tid = usages[0].tenant_id
    ids = [u.usage_record_id for u in usages]
    now = utcnow_naive()
    async with worker.sessions.begin() as db:
        if not await worker.leases.fence_batch(db, usages, owner, settle=False):
            raise LostLease
        pending = (await db.scalars(select(Detail).where(
            Detail.tenant_id == tid, Detail.usage_record_id.in_(ids), Detail.status == 'pending',
            Detail.ledger_entry_id.is_(None)).order_by(Detail.usage_record_id).with_for_update())).all()
        if len(pending) != len(usages):
            raise LostLease
        records = []
        for u, d, item in zip(usages, pending, payloads, strict=True):
            if (u.usage_record_id != d.usage_record_id or u.event_id != d.event_id
                    or item['billing_detail_id'] != str(d.id)):
                raise LostLease
            d.retry_count += 1
            records.append(dict(usage_record_id=u.usage_record_id, event_id=u.event_id, tenant_id=tid,
                                status='retrying', reason=reason, last_error=reason, retry_count=1,
                                updated_at=now, payload={'price_version_id': str(u.price_version_id),
                                                        'billing_detail_id': str(d.id)}))
        status = 'retrying'
        if reason == 'ledger_config':
            if worker.max_retries == 0:
                for record in records:
                    record['status'] = 'manual'
            status = case((Issue.retry_count >= worker.max_retries, 'manual'), else_='retrying')
        stmt = insert(Issue).values(records)
        stmt = stmt.on_conflict_do_update(
            index_elements=[Issue.usage_record_id, Issue.reason], index_where=text("status <> 'resolved'"),
            set_={'retry_count': Issue.retry_count + 1, 'updated_at': now, 'status': status},
            where=(Issue.tenant_id == tid) & (Issue.event_id == stmt.excluded.event_id)
                  & Issue.status.in_(['open', 'retrying']),
        ).returning(Issue.retry_count)
        attempts = (await db.scalars(stmt)).all()
        if len(attempts) != len(ids):
            logger.warning('Billing issue state or identity conflict tenant=%s reason=%s rejected=%d',
                           tid, reason, len(ids) - len(attempts))
            raise LostLease
    if worker.max_retries + 1 in attempts:
        logger.error('Batch settlement entering slow recovery tenant=%s reason=%s count=%d', tid, reason, len(ids))
