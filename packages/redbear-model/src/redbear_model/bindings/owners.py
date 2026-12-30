"""引用所属服务的查询协议。不同服务可以使用完全独立的 PostgreSQL 实例。"""

from uuid import UUID

from sqlalchemy.orm import Session

from . import application, client, identity, knowledge, memory
from .contracts import Owner, Query, References, WorkspaceScope
from .source import Source

_READ = {
    "identity": identity.read,
    "application": application.read,
    "knowledge": knowledge.read,
}


def _scopes(
    db: Session, spaces: list[UUID], tenant: UUID | None = None,
) -> dict[UUID, WorkspaceScope]:
    host = db.info.get("community_api")
    if host is None or "identity" in host.independent:
        return client.resolve(spaces, embedding_tenant=tenant)
    scopes = identity.resolve_local(db, spaces, tenant)
    if scopes.keys() != set(spaces):
        raise client.Unavailable("无法核实空间归属")
    return scopes


def query_local(db: Session, owner: Owner, query: Query) -> References:
    if query.impact and not query.model_ids:
        raise client.Unavailable("影响检查缺少模型范围")
    if query.public:
        if not query.impact or owner == "memory" or query.workspace_ids:
            raise client.Unavailable("公共模型范围只用于指定模型的影响检查")
        client.verify_public(query.tenant_id, query.model_ids)
    if owner != "identity" and not query.public:
        if not query.workspace_ids:
            raise client.Unavailable("缺少空间范围")
        scopes = _scopes(
            db, query.workspace_ids,
            query.tenant_id if owner == "memory" else None,
        )
        if any(scope.tenant_id != query.tenant_id for scope in scopes.values()):
            raise client.Unavailable("空间与租户不匹配")
    elif owner == "identity" and query.workspace_ids:
        raise client.Unavailable("空间范围由身份服务确定")
    src = Source(db, owner, query)
    if owner == "memory":
        memory.read(src, scopes)
    else:
        _READ[owner](src)
    if src.data.invalid:
        raise client.Unavailable("存在无法解析的引用")
    return src.data
