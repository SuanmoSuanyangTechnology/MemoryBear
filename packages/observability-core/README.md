# observability-core

Shared trace context, request logging and console logging for MemoryBear services.

- `trace.py` / `middleware.py`: `X-Trace-Id` primary, W3C `traceparent` fallback.
- `logging.py`: one root handler, text or JSON, uvicorn log takeover.
- `redaction.py`: credential redaction shared by filters and formatters.
- `request_logging.py`: one completion record per HTTP request; failure-state
  contract is `request.state.app_failure`. Exact `skip_paths` (health probes)
  bypass request logging entirely.

Runtime dependencies are intentionally empty: every host service already ships
starlette/fastapi, and service images pin their own versions.
