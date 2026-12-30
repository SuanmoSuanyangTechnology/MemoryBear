"""Stream-driven billing worker. Shared ops-beat schedules reconciliation only."""
import asyncio
import logging
from contextlib import AsyncExitStack
from contextvars import copy_context
from functools import lru_cache
from threading import Event, Thread

from celery import Celery
from celery.signals import worker_process_init, worker_process_shutdown, worker_shutdown, worker_ready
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
        self.start_lock = asyncio.Lock()
        self.listener = None
        self.thread = None
        self.supervisor = None
        self.stopping = Event()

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

    def _listener_done(self, task):
        if not task.cancelled():
            error = task.exception()
            if error:
                logging.getLogger(__name__).error('Billing listener exited error=%s', type(error).__name__)
        if not self.stopping.is_set():
            task.get_loop().stop()

    def supervise(self):
        loop = self.runner.get_loop()
        while not self.stopping.is_set():
            # Only replace a finished task. A stopped loop may still own an in-flight grant.
            if self.listener is None or self.listener.done():
                self.listener = loop.create_task(self.listen())
                self.listener.add_done_callback(self._listener_done)
            self.thread = Thread(target=loop.run_forever, name='billing-stream', daemon=True)
            self.thread.start()
            self.thread.join()
            if not self.stopping.is_set():
                logging.getLogger(__name__).warning('Billing stream thread exited; restarting in 1s')
                self.stopping.wait(1)

    async def listen(self):
        while True:
            try:
                await self.tick(reconcile=False, wait=True)
            except Exception as exc:
                logging.getLogger(__name__).warning('Billing listener retry error=%s', type(exc).__name__)
                await asyncio.sleep(1)

    async def tick(self, *, reconcile: bool, wait=False) -> None:
        async with self.start_lock:
            if self.worker is None:
                await self._start()
        if reconcile:
            # Bound catch-up work so the next normal tick isn't starved by a backlog.
            for _ in range(5):
                if await self.worker.run_once(100, count_claimed=True) < 100:
                    break
        else:
            await self.worker.consume_once(wait=wait)

    def run_tick(self, *, reconcile):
        coro = self.tick(reconcile=reconcile)
        context = copy_context()
        if self.supervisor is not None:  # solo pool: keep Redis and DB on the listener loop
            future = context.run(
                lambda: asyncio.run_coroutine_threadsafe(coro, self.runner.get_loop())
            )
            return future.result()
        return self.runner.run(coro, context=context)


@lru_cache(maxsize=1)
def _process():
    return _Process()


@worker_process_init.connect
def _reset_after_fork(**kwargs):
    # Replacement children inherit the parent's loop, but not its listener thread.
    _process.cache_clear()


@worker_ready.connect
def _listen(**kwargs):
    # Start once in the worker parent after prefork, without occupying a Celery slot.
    process = _process()
    if process.supervisor is not None:
        return
    process.runner.get_loop()
    process.supervisor = Thread(target=process.supervise, name='billing-supervisor', daemon=True)
    process.supervisor.start()


@worker_process_shutdown.connect
@worker_shutdown.connect
def _shutdown(**kwargs):
    if _process.cache_info().currsize:
        process = _process()
        _process.cache_clear()
        try:
            if process.supervisor is not None:
                process.stopping.set()
                loop = process.runner.get_loop()
                loop.call_soon_threadsafe(loop.stop)
                process.supervisor.join()
                # Consume a queued stop if shutdown interrupted restart backoff.
                loop.call_soon(loop.stop)
                loop.run_forever()
            with process.runner as runner:
                if process.listener is not None:
                    process.listener.cancel()
                    async def drain():
                        await asyncio.gather(process.listener, return_exceptions=True)
                    runner.run(drain())
                runner.run(process.resources.aclose())
        except Exception:
            logging.getLogger(__name__).exception('Billing worker shutdown failed')
        finally:
            process.worker = None


@celery_app.task(name='model.billing.consume')
def consume() -> None:
    process = _process()
    process.run_tick(reconcile=False)


@celery_app.task(name='model.billing.reconcile')
def reconcile() -> None:
    process = _process()
    process.run_tick(reconcile=True)
