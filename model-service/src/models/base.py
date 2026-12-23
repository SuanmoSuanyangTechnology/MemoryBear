"""model-service local model bases.

- ServiceBase: model-domain tables owned by this service migration chain.
  The four existing model tables (model_configs / model_bases / model_channels /
  model_usage_records) and the three supply tables are managed by this chain.
  The tenants FK anchor remains in HOST_OWNED_TABLES and is excluded from this
  chain.
- ReadOnlyBase: read-only mappings of tables owned by other services / the
  monolith (apps / app_releases / workspaces / workspace_default_model_presets /
  tenant_subscriptions). Their schema is managed by the owning side and no
  migrations are generated here. The mappings declare no FK and no
  relationships; keep them in sync when the owning side renames or drops
  columns.
"""
from datetime import UTC, datetime

from sqlalchemy.orm import DeclarativeBase


class ServiceBase(DeclarativeBase):
    pass


class ReadOnlyBase(DeclarativeBase):
    pass


# Tables this service writes at runtime: the only DML targets allowed by
# scripts/check_no_host_writes.py. All model-domain tables are now owned by
# this service migration chain; workspace_default_model_presets is a host
# table written here only through the explicit compatibility boundary.
SERVICE_WRITE_TABLES = frozenset(
    {
        "model_configs",
        "model_bases",
        "model_channels",
        "model_usage_records",
        "model_catalog_sync_jobs",
        "model_catalog_sync_items",
        "model_price_versions",
        "workspace_default_model_presets",
        "model_billing_details",
        "model_billing_exceptions"
    }
)

# Denylist for the service migration chain include_object: host FK anchors.
HOST_OWNED_TABLES = frozenset(
    {
        "tenants",
    }
)


def utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)
