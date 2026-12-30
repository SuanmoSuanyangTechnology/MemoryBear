"""One-shot SpeedBear catalog bootstrap run after ``alembic upgrade head``.

Reuses the TE catalog sync chain (start -> fetch -> apply -> official public
configs -> default preset backfill) so a new environment has priced, listed
official models without manual clicking:

    python -m src.catalog_bootstrap

Exit code 0 only when the sync job reaches ``succeeded``. The chain is
idempotent: existing models match by ``upstream_catalog_id`` and manual
listing/pricing state is never overwritten.
"""

from __future__ import annotations

import argparse
import logging
import uuid
from typing import Any

from observability_core.logging import setup_logging

from .bootstrap import get_settings
from .config import ModelServiceSettings, configure_settings
from .i18n import configure as configure_i18n
from .i18n import load_catalogs
from .infrastructure import redis as infrastructure_redis
from .runtime import ProcessRuntime
from .sensitive import SensitiveDataFilter
from .services.model_catalog_service import (
    ModelCatalogSyncService,
    run_catalog_sync_job,
    serialize_sync_job,
)

logger = logging.getLogger(__name__)

SYSTEM_ACTOR_ID = uuid.UUID(int=0)


def run_catalog_bootstrap(
    settings: ModelServiceSettings | None = None,
    *,
    runtime: ProcessRuntime | None = None,
) -> dict[str, Any]:
    resolved = settings or get_settings()
    configure_settings(resolved)
    SensitiveDataFilter.configure(resolved)
    active_runtime = runtime or ProcessRuntime(resolved)
    infrastructure_redis.configure(active_runtime.redis)
    with active_runtime.database.sync_session() as db:
        job = ModelCatalogSyncService.start(db, requested_by=SYSTEM_ACTOR_ID)
        job_id = job.id
        logger.info("Catalog bootstrap job accepted job_id=%s status=%s", job_id, job.status)
    run_catalog_sync_job(active_runtime, job_id)
    with active_runtime.database.sync_session() as db:
        job = ModelCatalogSyncService.get_job(db, job_id)
        return serialize_sync_job(job)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    settings = get_settings()
    setup_logging(
        service_name="model-service-catalog-bootstrap",
        level=settings.model_service_log_level,
        log_format=settings.model_service_log_format,
    )
    load_catalogs()
    configure_i18n(settings.i18n_default_language)
    try:
        result = run_catalog_bootstrap(settings)
    except Exception as exc:
        logger.exception("Catalog bootstrap failed: %s", type(exc).__name__)
        return 1
    if result["status"] != "succeeded":
        logger.error(
            "Catalog bootstrap failed job_id=%s status=%s error=%s",
            result["job_id"],
            result["status"],
            result.get("error_message"),
        )
        return 1
    logger.info(
        "Catalog bootstrap finished job_id=%s counts=%s",
        result["job_id"],
        result["counts"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
