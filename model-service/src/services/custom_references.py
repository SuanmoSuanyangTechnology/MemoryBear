"""专用连接的引用检查。由各业务返回有效引用，模型服务展开连接和分组。"""

from uuid import UUID

from redbear_model.bindings import client, model
from redbear_model.bindings.contracts import Query
from sqlalchemy.orm import Session

from ..api.dependencies import Principal
from ..errors import BizCode, BusinessException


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


def check_references(db: Session, principal: Principal, ids: list[UUID]) -> None:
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
    visible = set(refs.visible)
    for row in refs.bindings:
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
