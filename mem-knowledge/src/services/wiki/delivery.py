"""独立页面 Worker 的有限执行与 CAS 发布。"""

import logging
import math
from contextlib import ExitStack

from billiard.exceptions import SoftTimeLimitExceeded
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as DatabaseTimeoutError

from ...models.owned.wiki import utcnow
from ...processing.links import wiki_observation
from ...processing.telemetry import note
from ...rag.wiki.config import PAGE_QUEUE, PAGE_TASK, WikiDeferred, WikiError, WikiSuperseded
from ...rag.wiki.diagnostics import diagnostic_json, exception_details
from ...rag.wiki.pipeline import generate_page
from ...repositories.wiki import deliveries
from .execution import dispatcher
from .heartbeat import heartbeat
from .lease import page_lease
from .runtime import make_model, transaction

logger = logging.getLogger(__name__)


def send_page(runtime, message, delay=0, remaining=None, *, confirm=True):
    seconds = runtime.settings.kb_wiki_page_seconds if remaining is None else remaining
    dispatcher(runtime).send_sync(
        PAGE_TASK,
        kwargs=message,
        queue=PAGE_QUEUE,
        task_id=message["attempt_id"],
        countdown=delay,
        soft_time_limit=max(1, min(runtime.settings.kb_task_soft_time_limit_seconds, seconds)),
    )
    if confirm and not delay:
        transaction(runtime, deliveries.confirm_sent, [message])


class PageClaimUnavailable(RuntimeError):
    """领取事务未确认。由 Celery 用原消息身份重试，不计为一次页面执行。"""

    def __init__(self, receipt=None, *, retry_after=0):
        super().__init__("WIKI_STATE_UNAVAILABLE")
        self.receipt = receipt
        self.retry_after = retry_after


def _claim_transaction(runtime, operation, *args, retry_after=0, **kwargs):
    try:
        return transaction(runtime, operation, *args, **kwargs)
    except (InterfaceError, OperationalError, DatabaseTimeoutError) as exc:
        receipt = kwargs.get("receipt")
        raise PageClaimUnavailable(
            receipt.lease if receipt else None, retry_after=retry_after,
        ) from exc


def run_delivery(runtime, message, *, claim_lease=None):
    from ..wiki_faq import publish_pending

    settings = runtime.settings
    seconds = settings.kb_wiki_page_seconds
    with ExitStack() as stack:
        try:
            owned = stack.enter_context(
                page_lease(runtime.redis.sync_client(), message["kb_id"], message["page_id"])
            )
        except WikiDeferred as exc:
            if claim_lease:
                # 上次事务可能已经领取。拿到 Redis 租约后才能核对它的回执。
                raise PageClaimUnavailable(claim_lease) from exc
            successor, delay = _claim_transaction(
                runtime, deliveries.defer_lock, message, exc, settings,
                retry_after=settings.kb_wiki_retry_delay_seconds + 1,
            )
            if successor and not settings.wiki_recovery_enabled(message["kb_id"]):
                send_page(runtime, successor, delay)
            return {"status": "retry_wait" if delay else "failed", "error_code": exc.code}

        receipt = deliveries.ClaimReceipt(claim_lease)
        try:
            seen, deadline = _claim_transaction(
                runtime, deliveries.claim, message, seconds, receipt=receipt,
            )
        except deliveries.ClaimExpired:
            successor = transaction(runtime, deliveries.recover, message, "running", settings)
            if not successor:
                return {"status": "failed", "error_code": "WIKI_WORKER_LOSS_EXHAUSTED"}
            stack.close()
            send_page(runtime, successor)
            return {"status": "retry_wait"}
        with heartbeat(runtime, deliveries.renew, message, seconds):
            try:
                result, successor, delay = _run_claimed(runtime, message, seen, deadline, owned)
            except WikiSuperseded:
                successor = transaction(runtime, deliveries.superseded, message)
                if successor:
                    stack.close()
                    send_page(runtime, successor)
                raise

    # 重试退避和后续通知不消耗执行预算。实际发布仍由领取后的数据库截止时间约束。
    remaining = math.ceil((deadline - utcnow()).total_seconds()) if delay else None
    # 释放当前页 Redis 锁后再通知后继，避免刚发出的尝试争抢上一轮的锁。
    publish_pending(runtime, message["kb_id"], message["page_id"])
    if successor and not (delay and settings.wiki_recovery_enabled(message["kb_id"])):
        send_page(runtime, successor, delay, remaining)
    return result


def _run_claimed(runtime, message, seen, deadline, owned):
    settings = runtime.settings
    snapshot = None

    def check_deadline():
        if utcnow() >= deadline:
            raise WikiError("WIKI_PAGE_TIME_EXHAUSTED", retryable=False)

    def before_request(stage):
        check_deadline()
        if stage == "wiki_evidence_compact_v1":
            transaction(
                runtime, deliveries.spend_compaction, message, settings.kb_wiki_compact_calls
            )

    delay = 0
    with ExitStack() as calls:
        try:
            while True:
                seen, snapshot = transaction(runtime, deliveries.read_attempt, message)
                check_deadline()
                calls.enter_context(wiki_observation(runtime, snapshot, "wiki.reduce"))
                model = None
                if snapshot and snapshot["sources"] and snapshot["page_type"] != "summary":
                    model = make_model(runtime, snapshot)
                    model.before_request, model.check_deadline = before_request, check_deadline
                result = generate_page(model, snapshot) if snapshot else None
                owned()
                try:
                    result, successor = transaction(
                        runtime, deliveries.commit, message, seen, snapshot, result
                    )
                    published = result and result["status"] == "ready"
                    note(result="published" if published else "skipped",
                         outputs={"生成页数": 1 if published else 0})
                    break
                except WikiDeferred as exc:
                    if exc.code not in {
                        "WIKI_CAS_CONFLICT",
                        "WIKI_INPUT_CHANGED",
                        "WIKI_PARTICIPANT_CHANGED",
                    }:
                        raise
                    if not transaction(
                        runtime, deliveries.retry_cas, message, settings.kb_wiki_cas_retries
                    ):
                        raise WikiError("WIKI_CAS_BUDGET_EXHAUSTED", retryable=False) from exc
                    note(result="retry", code=exc.code)
                    calls.close()
                    logger.info("Wiki 页面发生版本冲突，将重新读取素材 kb_id=%s page_id=%s "
                                "delivery_id=%s attempt_id=%s reason=%s",
                                message["kb_id"], message["page_id"], message["delivery_id"],
                                message["attempt_id"], exc.code)
        except WikiSuperseded:
            raise
        except Exception as exc:
            error = exc if isinstance(exc, WikiError) else WikiError("WIKI_EXECUTION_FAILED")
            if isinstance(exc, SoftTimeLimitExceeded) or utcnow() >= deadline:
                error = WikiError("WIKI_PAGE_TIME_EXHAUSTED", retryable=False)
            snapshot = getattr(exc, "wiki_snapshot", snapshot)
            error.diagnostics = {**exception_details(exc), **message, "error_code": error.code}
            logger.error("Wiki 页面生成失败 %s", diagnostic_json(error.diagnostics))
            successor, delay = transaction(
                runtime, deliveries.fail, message, seen, snapshot, error, settings
            )
            status = "retry_wait" if delay else "failed"
            if successor and successor["delivery_id"] != message["delivery_id"]:
                status = "superseded"
            note(result={"retry_wait": "retry", "failed": "failure"}.get(status, "superseded"),
                 code=error.code, exc=exc)
            result = {"status": status, "error_code": error.code}
    return result, successor, delay


def rerun_page(runtime, kb_id, page_id):
    with page_lease(runtime.redis.sync_client(), kb_id, page_id):
        message = transaction(runtime, deliveries.manual_rerun, kb_id, page_id)
    if message:
        send_page(runtime, message)
    return bool(message)
