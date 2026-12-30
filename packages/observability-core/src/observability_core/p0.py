"""Opt-in P0 telemetry. Providers and exporters belong to the injected SDK."""
from __future__ import annotations

import asyncio
import inspect
import time
from functools import lru_cache

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

_PROBES = frozenset({"/healthz", "/ready", "/health", "/health/live", "/health/ready",
                     "/internal/v1/health/live", "/internal/v1/health/ready",
                     "/metrics", "/internal/v1/metrics", "/internal/metrics"})


@lru_cache(maxsize=1)
def _instruments():
    try:
        from opentelemetry import metrics
    except ImportError:
        return None
    meter = metrics.get_meter("memorybear.p0")
    return (meter.create_counter("memorybear.http.requests"),
            meter.create_histogram("memorybear.http.duration", unit="s"),
            meter.create_counter("memorybear.login.attempts"))


def record_login(success: bool) -> None:
    try:
        instruments = _instruments()
        if instruments:
            instruments[2].add(1, {"result": "success" if success else "failure"})
    except Exception:
        # A failing SDK must not change authentication results.
        return


class RequestMetrics:
    def __init__(self, app, service_name: str):
        self.app = app
        self.service = service_name

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        if scope['method'] == 'GET' and scope['path'] in _PROBES:
            scope['_p0_probe'] = True
            return await self.app(scope, receive, send)
        started = time.monotonic()
        status = None
        cancelled = False
        finished = None

        async def observe(message):
            nonlocal status, finished
            if message['type'] == 'http.response.start':
                status = message['status']
            await send(message)
            if message['type'] == 'http.response.body' and not message.get('more_body'):
                finished = time.monotonic()

        try:
            await self.app(scope, receive, observe)
        except asyncio.CancelledError:
            # Cancellation after the final body only interrupts background work.
            cancelled = finished is None
            raise
        finally:
            try:
                instruments = _instruments()
                if instruments:
                    method = scope['method']
                    outcome = '5xx' if status is None else f'{status // 100}xx'
                    tags = {'service': self.service, 'status_class': 'cancelled' if cancelled else outcome,
                            'route': getattr(scope.get('route'), 'path', 'unmatched'),
                            'method': method if method in ('GET','POST','PUT','PATCH','DELETE','HEAD','OPTIONS') else 'OTHER'}
                    # Keep the histogram cardinality unchanged; split errors only on counts.
                    if status is not None and 400 <= status < 600:
                        instruments[0].add(1, {**tags, 'status_code': str(status)})
                    else:
                        instruments[0].add(1, tags)
                    instruments[1].record((finished or time.monotonic()) - started, tags)
            except Exception:
                pass  # Preserve exceptions, cancellation and already-sent responses.


def install_p0(app, *, service_name: str, readiness=None, timeout: float = 4.0):
    """Register only missing probe paths; keep legacy contracts untouched."""
    async def live():
        return {"status": "ok"}

    # Keep at most one outstanding synchronous DB check, even after timeout.
    pending = None

    async def ready():
        nonlocal pending
        try:
            async with asyncio.timeout(timeout):
                if inspect.iscoroutinefunction(readiness):
                    ok = await readiness()
                else:
                    if pending is None or pending.done():
                        pending = asyncio.create_task(run_in_threadpool(readiness))
                        pending.add_done_callback(lambda t: None if t.cancelled() else t.exception())
                    ok = await asyncio.shield(pending)
        except Exception:
            ok = False
        if ok is True:
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "not_ready", "code": "NOT_READY"}, status_code=503)

    paths = {getattr(route, 'path', None) for route in app.routes}
    if '/healthz' not in paths:
        app.add_api_route('/healthz', live, methods=['GET'], include_in_schema=False)
    if '/ready' not in paths and readiness is not None:
        app.add_api_route('/ready', ready, methods=['GET'], include_in_schema=False)
    app.add_middleware(RequestMetrics, service_name=service_name)
