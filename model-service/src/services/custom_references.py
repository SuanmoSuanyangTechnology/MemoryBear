"""专用连接的引用检查。由各业务返回有效引用，模型服务展开连接和分组。"""

from uuid import UUID

from redbear_model.bindings import client, model
from redbear_model.bindings.contracts import Query
from sqlalchemy.orm import Session

from ..api.dependencies import Principal
from ..errors import BizCode, BusinessException
from ..models.models_model import ModelConfig


def _end_read_transaction(db: Session) -> None:
    """Release the caller's read transaction before any cross-service RPC."""
    rollback = getattr(db, "rollback", None)
    if not callable(rollback):
        return
    if not getattr(db, "in_transaction", lambda: False)():
        return
    if getattr(db, "new", None) or getattr(db, "dirty", None) or getattr(db, "deleted", None):
        return
    rollback()


def check_references(
    db: Session, principal: Principal, ids: list[UUID], after: dict | None = None
) -> None:
    if not ids:
        return
    try:
        members = model.groups(db, principal.tenant_id)
        _end_read_transaction(db)
        refs = model.references(
            None,
            Query(
                tenant_id=principal.tenant_id,
                model_ids=ids,
                actor_id=principal.actor_id,
                workspace_id=principal.workspace_id,
            ),
            members=members,
        )
    except client.Unavailable as exc:
        raise BusinessException("引用检查未完成，请稍后重试", BizCode.SERVICE_UNAVAILABLE) from exc
    locations: set[str] = set()
    features = set(after["features"]) if after is not None else set()
    visible = set(refs.visible)
    for row in refs.bindings:
        if (
            after is not None
            and row.family == after["type"]
            and "text" in after["input_modalities"]
            and row.modality in after["input_modalities"]
            and (row.family != "llm" or "text" in after["output_modalities"])
            and features.issuperset(row.features)
        ):
            continue
        if row.workspace_id is None or row.workspace_id in visible:
            label = row.label or row.source
            if row.version is not None:
                label = f"{label} v{row.version}"
            locations.add(f"{label} ({row.source}/{row.slot})")
        else:
            locations.add("其他空间存在占用")
    if locations:
        raise BusinessException(
            "请先解除引用，" + "、".join(sorted(locations)), BizCode.RESOURCE_IN_USE
        )


def check_vectors_state(states: list[tuple[UUID, bool | None]], tenant_id: UUID) -> None:
    if not states:
        return
    message = "无法排除旧向量，请另建连接并切换重算"
    if any(indexed is not False for _, indexed in states):
        raise BusinessException(message, BizCode.STATE_CONFLICT)
    ids = [model_id for model_id, _ in states]
    try:
        prior = client.collect(
            Query(tenant_id=tenant_id, model_ids=ids, history=True)
        ).prior
    except client.Unavailable as exc:
        raise BusinessException(message, BizCode.SERVICE_UNAVAILABLE) from exc
    if prior:
        raise BusinessException(message, BizCode.STATE_CONFLICT)


def check_vectors(db: Session, models: list[ModelConfig]) -> None:
    if not models:
        return
    check_vectors_state(
        [(m.id, m.custom_indexed) for m in models], models[0].tenant_id
    )
