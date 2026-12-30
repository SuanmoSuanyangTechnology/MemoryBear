"""Create shared public configs for official models and drop per-tenant copies.

Official SpeedBear models now use one public ``model_configs`` row per catalog
``ModelBase``. Existing per-tenant official copies are deleted; foreign keys that
reference those rows are repointed to the public row first so the delete never
fails on FK constraints. JSON references outside relational columns are left as
accepted by the cleanup decision.

Revision ID: d4b8f1a6c2e9
Revises: b1f4c2d8e6a3
Create Date: 2026-12-28 17:00:00
"""
from __future__ import annotations

import json
import os
import uuid

import sqlalchemy as sa
from alembic import op

revision = "d4b8f1a6c2e9"
down_revision = "b1f4c2d8e6a3"
branch_labels = None
depends_on = None

_PROVIDER = "speedbear"
_SYSTEM_TENANT_DEFAULT = "00000000-0000-0000-0000-000000000000"


def _display_name(metadata: object, name: str) -> str:
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = None
    if isinstance(metadata, dict):
        value = metadata.get("display_name")
        if value:
            return str(value)
    return str(name or "")


def _normalize_type(value: object) -> str:
    normalized = str(value or "").lower()
    return "llm" if normalized == "chat" else normalized


def _resolve_tenant_id(conn, preferred: uuid.UUID) -> uuid.UUID | None:
    if conn.execute(sa.text("SELECT 1 FROM tenants WHERE id = :id"), {"id": preferred}).first():
        return preferred
    row = conn.execute(sa.text("SELECT id FROM tenants ORDER BY id LIMIT 1")).first()
    return row[0] if row else None


def _insert_public_config(conn, model, tenant_id: uuid.UUID, now) -> uuid.UUID:
    config_id = uuid.uuid4()
    conn.execute(
        sa.text(
            """
            INSERT INTO model_configs (
                id, tenant_id, model_id, channel_id, provider, name, display_name, type,
                logo, description, capability, is_omni, input_modalities, output_modalities,
                features, config, is_public, is_composite, load_balance_strategy,
                is_active, created_at, updated_at
            ) VALUES (
                :id, :tenant_id, :model_id, NULL, :provider, :name, :display_name, :type,
                :logo, :description, :capability, :is_omni, :input_modalities, :output_modalities,
                :features, CAST(:config AS json), true, false, 'none',
                true, :now, :now
            )
            """
        ),
        {
            "id": config_id,
            "tenant_id": tenant_id,
            "model_id": model.id,
            "provider": _PROVIDER,
            "name": model.name,
            "display_name": _display_name(model.upstream_metadata, model.name),
            "type": _normalize_type(model.type),
            "logo": model.logo,
            "description": model.description,
            "capability": list(model.capability or []),
            "is_omni": bool(model.is_omni),
            "input_modalities": list(model.input_modalities or []),
            "output_modalities": list(model.output_modalities or []),
            "features": list(model.features or []),
            "config": json.dumps({}),
            "now": now,
        },
    )
    return config_id


def _update_public_config(conn, config_id: uuid.UUID, model, now) -> None:
    conn.execute(
        sa.text(
            """
            UPDATE model_configs SET
                model_id = :model_id,
                channel_id = NULL,
                provider = :provider,
                name = :name,
                display_name = :display_name,
                type = :type,
                logo = :logo,
                description = :description,
                capability = :capability,
                is_omni = :is_omni,
                input_modalities = :input_modalities,
                output_modalities = :output_modalities,
                features = :features,
                config = CASE
                    WHEN config IS NULL THEN config
                    WHEN json_typeof(config) = 'object'
                        THEN (config::jsonb - 'upstream_model_id')::json
                    ELSE config
                END,
                is_public = true,
                is_composite = false,
                is_active = true,
                updated_at = :now
            WHERE id = :id
            """
        ),
        {
            "id": config_id,
            "model_id": model.id,
            "provider": _PROVIDER,
            "name": model.name,
            "display_name": _display_name(model.upstream_metadata, model.name),
            "type": _normalize_type(model.type),
            "logo": model.logo,
            "description": model.description,
            "capability": list(model.capability or []),
            "is_omni": bool(model.is_omni),
            "input_modalities": list(model.input_modalities or []),
            "output_modalities": list(model.output_modalities or []),
            "features": list(model.features or []),
            "now": now,
        },
    )


def _referencing_columns(conn) -> list[tuple[str, str, str]]:
    rows = conn.execute(
        sa.text(
            """
            SELECT ns.nspname AS schema_name, cl.relname AS table_name, att.attname AS column_name
            FROM pg_constraint con
            JOIN pg_class cl ON cl.oid = con.conrelid
            JOIN pg_namespace ns ON ns.oid = cl.relnamespace
            JOIN pg_attribute att
              ON att.attrelid = con.conrelid AND att.attnum = ANY(con.conkey)
            WHERE con.contype = 'f' AND con.confrelid = 'model_configs'::regclass
            ORDER BY ns.nspname, cl.relname, att.attnum
            """
        )
    ).mappings().all()
    return [
        (row["schema_name"], row["table_name"], row["column_name"]) for row in rows
    ]


def upgrade() -> None:
    conn = op.get_bind()
    op.create_index(
        "uq_platform_public_model",
        "model_configs",
        ["model_id"],
        unique=True,
        postgresql_where=sa.text(
            "channel_id IS NULL AND is_public AND model_id IS NOT NULL"
        ),
    )
    now = conn.execute(sa.text("SELECT (now() AT TIME ZONE 'UTC')")).scalar()
    try:
        preferred_tenant = uuid.UUID(
            os.getenv("SPEEDBEAR_SYSTEM_TENANT_ID", _SYSTEM_TENANT_DEFAULT)
        )
    except ValueError:
        preferred_tenant = uuid.UUID(_SYSTEM_TENANT_DEFAULT)

    models = conn.execute(
        sa.text(
            """
            SELECT id, name, type, logo, description, capability, is_omni,
                   input_modalities, output_modalities, features,
                   upstream_catalog_id, upstream_metadata, listing_status
            FROM model_bases
            WHERE provider = :provider AND is_official = true
            ORDER BY id
            """
        ),
        {"provider": _PROVIDER},
    ).mappings().all()
    if not models:
        return

    public_rows = conn.execute(
        sa.text(
            """
            SELECT id, tenant_id, model_id, name, display_name, config, created_at
            FROM model_configs
            WHERE provider = :provider AND channel_id IS NULL AND is_public = true
            ORDER BY created_at NULLS LAST, id
            """
        ),
        {"provider": _PROVIDER},
    ).mappings().all()
    model_by_alias: dict[str, dict] = {}
    for model in models:
        for alias in (model.name, _display_name(model.upstream_metadata, model.name)):
            key = str(alias or "").strip().lower()
            if key:
                model_by_alias.setdefault(key, model)
    public_by_model: dict[str, object] = {}
    legacy_by_model: dict[str, object] = {}
    for row in public_rows:
        if row["model_id"] is not None:
            public_by_model.setdefault(str(row["model_id"]), row["id"])
            continue
        matched = None
        for value in (row["name"], row["display_name"]):
            key = str(value or "").strip().lower()
            if key and key in model_by_alias:
                matched = model_by_alias[key]
                break
        if matched is not None:
            legacy_by_model.setdefault(str(matched.id), row["id"])

    tenant_copies = conn.execute(
        sa.text(
            """
            SELECT mc.id AS config_id, mc.model_id AS model_id
            FROM model_configs mc
            JOIN model_bases mb ON mb.id = mc.model_id
            WHERE mc.provider = :provider AND mc.channel_id IS NULL
              AND mc.is_public = false
              AND mb.provider = :provider AND mb.is_official = true
            """
        ),
        {"provider": _PROVIDER},
    ).mappings().all()
    tenant_models = {str(row["model_id"]) for row in tenant_copies}

    targets = [
        model
        for model in models
        if model.listing_status == "listed"
        or str(model.id) in tenant_models
        or str(model.id) in legacy_by_model
    ]
    if not targets:
        return

    tenant_id = None
    public_by_model_id: dict[str, uuid.UUID] = {}
    for model in targets:
        key = str(model.id)
        public_id = public_by_model.get(key) or legacy_by_model.get(key)
        if public_id is not None:
            _update_public_config(conn, public_id, model, now)
        else:
            if tenant_id is None:
                tenant_id = _resolve_tenant_id(conn, preferred_tenant)
            if tenant_id is None:
                continue
            public_id = _insert_public_config(conn, model, tenant_id, now)
        public_by_model_id[key] = public_id

    deletable_ids = [
        row["config_id"]
        for row in tenant_copies
        if str(row["model_id"]) in public_by_model_id
    ]
    if not deletable_ids:
        return
    remap = {
        row["config_id"]: public_by_model_id[str(row["model_id"])]
        for row in tenant_copies
        if str(row["model_id"]) in public_by_model_id
    }
    for schema_name, table_name, column_name in _referencing_columns(conn):
        conn.execute(
            sa.text(
                f'UPDATE "{schema_name}"."{table_name}" SET "{column_name}" = :new '
                f'WHERE "{column_name}" = :old'
            ),
            [{"new": new, "old": old} for old, new in remap.items()],
        )
    conn.execute(
        sa.text("DELETE FROM model_configs WHERE id IN :ids").bindparams(
            sa.bindparam("ids", expanding=True)
        ),
        {"ids": deletable_ids},
    )


def downgrade() -> None:
    # The deleted per-tenant copies are not restored; rolling code back leaves
    # the single public official config in place.
    op.drop_index(
        "uq_platform_public_model",
        table_name="model_configs",
        postgresql_where=sa.text(
            "channel_id IS NULL AND is_public AND model_id IS NOT NULL"
        ),
    )
