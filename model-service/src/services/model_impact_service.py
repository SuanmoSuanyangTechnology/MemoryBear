"""模型引用门禁（M6 §18.2；2026-09-20 收窄）：删除/软停用前反查业务引用。

- 引用面为生效发布版本、空间槽位、默认预设、知识库和组合成员。
- 跨业务引用走所属服务的批量接口，分组声明由模型服务在本地检查。
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from redbear_model.bindings import client
from redbear_model.bindings.application import config_model_refs
from redbear_model.bindings.contracts import Query
from sqlalchemy import Text, or_, select
from sqlalchemy.orm import Session

from ..errors import BizCode, BusinessException
from ..models.models_model import ModelConfig, ModelProvider
from .channel_registry import parse_members


def config_ref_ids(
    config: Any,
    default_model_config_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """快照模型引用 id 收集（默认模型列 + JSON 引用键）：去重保序、非法 UUID 跳过。"""
    ref_ids: list[uuid.UUID] = []
    if default_model_config_id is not None:
        ref_ids.append(default_model_config_id)
    for raw in config_model_refs(config):
        try:
            parsed = uuid.UUID(str(raw))
        except (TypeError, ValueError):
            continue
        if parsed not in ref_ids:
            ref_ids.append(parsed)
    return ref_ids


def _composite_member_items(
    db: Session, base_pairs: set[tuple[str, str]], tenant_id: uuid.UUID | None
) -> list[dict]:
    """组合成员声明引用 (provider, name)：config 文本粗筛 → `parse_members` 同口径精确匹配。"""
    if not base_pairs:
        return []
    names = sorted({name for _, name in base_pairs})
    query = (
        db.query(ModelConfig.id, ModelConfig.name, ModelConfig.config)
        .filter(
            ModelConfig.provider == ModelProvider.COMPOSITE,
            ModelConfig.custom_removed_at.is_(None),
            or_(*[ModelConfig.config.cast(Text).like(f"%{name}%") for name in names]),
        )
        .order_by(ModelConfig.name)
    )
    if tenant_id is not None:
        query = query.filter(ModelConfig.tenant_id == tenant_id)
    items = []
    for row in query:
        for pair in parse_members(row.config):
            if pair in base_pairs:
                items.append(
                    {
                        "type": "composite_member",
                        "id": str(row.id),
                        "name": row.name,
                        "detail": f"组合成员: {pair[0]}/{pair[1]}",
                        "config_id": str(row.id),
                    }
                )
    return items


def _end_read_transaction(db: Session) -> None:
    rollback = getattr(db, "rollback", None)
    if not callable(rollback):
        return
    if not getattr(db, "in_transaction", lambda: False)():
        return
    if getattr(db, "new", None) or getattr(db, "dirty", None) or getattr(db, "deleted", None):
        return
    rollback()


def collect_model_impact(
    db: Session,
    config_ids: Iterable[uuid.UUID],
    base_pairs: Iterable[tuple[str, str]] | None = None,
    *,
    tenant_id: uuid.UUID | None = None,
) -> dict:
    """收集模型配置的业务引用清单：``{"total": int, "items": [...]}``。"""
    ids = list(dict.fromkeys(config_ids))
    pairs = set(base_pairs or ())
    if not ids and not pairs:
        return {"total": 0, "items": []}
    items: list[dict] = []
    if ids:
        scopes = defaultdict(list)
        for tid, mid, public in db.execute(
            select(ModelConfig.tenant_id, ModelConfig.id, ModelConfig.is_public).where(
                ModelConfig.id.in_(ids)
            )
        ):
            scopes[tid, public].append(mid)
        if sum(map(len, scopes.values())) != len(ids):
            raise BusinessException("模型引用范围不完整", BizCode.SERVICE_UNAVAILABLE)
        _end_read_transaction(db)
        try:
            for (tenant, public), members in scopes.items():
                items.extend(
                    client.collect(
                        Query(tenant_id=tenant, model_ids=members, impact=True, public=bool(public))
                    ).impacts
                )
        except client.Unavailable as exc:
            raise BusinessException(
                "引用服务不可用，请稍后重试", BizCode.SERVICE_UNAVAILABLE
            ) from exc
    items.extend(_composite_member_items(db, pairs, tenant_id))
    return {"total": len(items), "items": items}


__all__ = ["collect_model_impact", "config_model_refs", "config_ref_ids"]
