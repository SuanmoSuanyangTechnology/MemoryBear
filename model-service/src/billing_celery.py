"""Dedicated billing worker. The shared ops-beat owns both schedules."""
import asyncio
import logging
from contextlib import AsyncExitStack
from contextvars import copy_context
from functools import lru_cache

from celery import Celery
from celery.signals import worker_process_shutdown, worker_shutdown
from observability_core.celery_p0 import install_celery_p0

from .bootstrap import get_settings

install_celery_p0()
settings = get_settings()
queue = f'{settings.model_usage_stream_name}:billing:tasks'
celery_app = Celery('model_billing', broker=settings.redis_url_for_db(settings.redis_db_celery_broker))
celery_app.conf.update(
    task_default_queue=queue,
    task_ignore_result=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    accept_content=['json'],
)


class _Process:
    """Create pools after fork and keep them on one event loop across ticks."""
    def __init__(self):
        self.runner = asyncio.Runner()
        self.resources = AsyncExitStack()
        self.worker = None

    async def _start(self):
        from auth_sdk.billing import BillingTokens
        from .config import configure_settings
        from .infrastructure import redis
        from .runtime import ProcessRuntime
        from .services.billing_client import billing_client
        from .services.billing_runtime import BillingLeases, locked_quote
        from .services.billing_stream import BillingStream
        from .services.billing_worker import BillingWorker

        configure_settings(settings)
        async with AsyncExitStack() as stack:
            runtime = ProcessRuntime(settings)
            stack.push_async_callback(runtime.aclose)
            tokens = BillingTokens(
                "model-service", settings.identity_service_base_url,
                settings.model_service_billing_credential.get_secret_value(),
            )
            stack.push_async_callback(tokens.aclose)
            send = await stack.enter_async_context(billing_client(settings.ops_service_base_url, tokens))
            sessions = runtime.database._get_async_session_factory()
            max_call_seconds = max(settings.invoke_total_timeout_s, settings.invoke_llm_total_timeout_s,
                                   settings.invoke_media_total_timeout_s, settings.llm_timeout)
            leases = BillingLeases(sessions, max_call_seconds=max_call_seconds)
            worker = BillingWorker(sessions, leases, locked_quote,
                                   deduct=send, stream=BillingStream())
            redis.configure(runtime.redis)
            self.resources = stack.pop_all()
            self.worker = worker

    async def tick(self, *, reconcile: bool) -> None:
        if self.worker is None:
            await self._start()
        if reconcile:
            # Bound catch-up work so the next normal tick isn't starved by a backlog.
            for _ in range(5):
                if await self.worker.run_once(100, count_claimed=True) < 100:
                    break
        else:
            await self.worker.consume_once()


@lru_cache(maxsize=1)
def _process():
    return _Process()


@worker_process_shutdown.connect
@worker_shutdown.connect
def _shutdown(**kwargs):
    if _process.cache_info().currsize:
        process = _process()
        _process.cache_clear()
        try:
            with process.runner as runner:
                runner.run(process.resources.aclose())
        except Exception:
            logging.getLogger(__name__).exception('Billing worker shutdown failed')
        finally:
            process.worker = None


@celery_app.task(name='model.billing.consume')
def consume() -> None:
    process = _process()
    process.runner.run(process.tick(reconcile=False), context=copy_context())


@celery_app.task(name='model.billing.reconcile')
def reconcile() -> None:
    process = _process()
    process.runner.run(process.tick(reconcile=True), context=copy_context())
