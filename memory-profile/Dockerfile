FROM python:3.12-slim AS builder

ARG UV_VERSION=0.10.11
ENV UV_PROJECT_ENVIRONMENT=/app/.venv
RUN apt-get update && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "uv==${UV_VERSION}"
WORKDIR /build/memory-profile
COPY packages /build/packages
COPY memory-profile/pyproject.toml memory-profile/uv.lock memory-profile/README.md ./
COPY memory-profile/alembic.ini ./alembic.ini
COPY memory-profile/migrations ./migrations
COPY memory-profile/src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/app/.venv/bin:$PATH \
    PROFILE_HOST=0.0.0.0 \
    PROFILE_PORT=8080
RUN apt-get update && apt-get install -y --no-install-recommends libmagic1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 profile && useradd --uid 10001 --gid 10001 --no-create-home profile
WORKDIR /app
COPY --from=builder --chown=10001:10001 /app/.venv ./.venv
COPY --from=builder --chown=10001:10001 /build/memory-profile/alembic.ini ./alembic.ini
COPY --from=builder --chown=10001:10001 /build/memory-profile/migrations ./migrations
COPY --from=builder --chown=10001:10001 /build/memory-profile/src ./src
# mem_permission 经 PYTHONPATH 注入（与 enterprise 层同机制）：本服务锁
# sqlalchemy==2.1.5 / fastapi==0.165.0，与包声明的 2.0.44/0.119.0 冲突，
# 不能进 uv 依赖图；包只用两版共有的稳定 API。
COPY --from=builder --chown=10001:10001 /build/packages/permission-core/src /opt/permission-core/src
ENV PYTHONPATH=/opt/permission-core/src
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/internal/v1/health/live', timeout=2)"]
CMD ["uvicorn", "src.entry:app", "--host", "0.0.0.0", "--port", "8080", "--http", "zttp", "--http2", "--no-access-log"]
