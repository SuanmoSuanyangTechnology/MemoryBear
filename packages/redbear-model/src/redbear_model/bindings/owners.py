"""引用所属服务的查询与写入协议。不同服务可以使用完全独立的 PostgreSQL 实例。"""

from collections import defaultdict
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from . import application, client, identity, knowledge, memory
from .contracts import Owner, Query, References, Validation
from .source import Source

_READ = {
    "identity": identity.read,
    "application": application.read,
    "knowledge": knowledge.read,
    "memory": memory.read,
}
# 来自 ORM 或仓储的来源表，不能由 API 参数选择 SQL。
_SPACE = {
    "workspaces": ("identity", "SELECT id FROM workspaces WHERE id=ANY(:ids)"),
    "workspace_default_model_presets": (
        "identity",
        "SELECT id FROM workspaces WHERE is_active AND is_default_config",
    ),
    "knowledges": ("knowledge", "SELECT workspace_id FROM knowledges WHERE id=ANY(:ids)"),
    "chunk_index_builds": ("knowledge", "SELECT workspace_id FROM knowledges WHERE id=ANY(:ids)"),
    "memory_config": (
        "memory",
        """SELECT workspace_id FROM memory_config WHERE config_id=ANY(:ids)
             AND ((reflection_model_id IS NOT NULL AND reflection_model_id IS DISTINCT FROM llm_id)
               OR (emotion_model_id IS NOT NULL AND emotion_model_id IS DISTINCT FROM llm_id))""",
    ),
    "memory_reembed_jobs": (
        "memory",
        "SELECT workspace_id FROM memory_reembed_jobs WHERE id=ANY(:ids)",
    ),
    "apps": (
        "application",
        "SELECT workspace_id FROM apps WHERE id=ANY(:ids) AND ("
        + " OR ".join(
            f"EXISTS (SELECT 1 FROM {source} r WHERE r.app_id=apps.id)"
            for source in application._CONFIGS
        )
        + ")",
    ),
}
for _table in ("documents", "document_parser_configs"):
    _SPACE[_table] = (
        "knowledge",
        (
            "SELECT DISTINCT k.workspace_id FROM knowledges k "
            "JOIN documents d ON d.kb_id=k.id "
            "JOIN document_parser_configs p ON p.document_id=d.id "
            "WHERE d.id=ANY(:ids) AND (p.vision_model_id IS NOT NULL "
            "OR p.audio_model_id IS NOT NULL OR p.video_model_id IS NOT NULL)"
        ),
    )
for _table in application._CONFIGS:
    _SPACE[_table] = (
        "application",
        (
            f"SELECT DISTINCT a.workspace_id FROM apps a "
            f"JOIN {_table} r ON a.id=r.app_id WHERE r.id=ANY(:ids)"
        ),
    )


def _lock(
    db: Session, owner: Owner, tenant: UUID, *, writing: bool, model_ids: Sequence[UUID] = (),
) -> None:
    """公共模型跨租户可见。先锁所属租户，再按 ID 有序锁定模型，持有到本地提交。"""
    if db.connection().get_isolation_level() != "READ COMMITTED":
        raise client.Unavailable("引用保护需要 READ COMMITTED")
    keys = [f"model-references:{owner}:{tenant}"]
    keys.extend(f"public-model:{owner}:{mid}" for mid in sorted(set(model_ids)))
    if not writing:
        db.execute(text("SET LOCAL lock_timeout = '3s'"))
    lock = "pg_advisory_xact_lock_shared" if writing else "pg_advisory_xact_lock"
    db.execute(
        text(f"""
            SELECT {lock}(hashtextextended(key, 0))
            FROM unnest(CAST(:keys AS text[])) WITH ORDINALITY AS k(key, pos) ORDER BY pos
        """),
        {"keys": keys},
    )


def verify_public(tenant: UUID, ids: list[UUID]) -> None:
    """放宽空间过滤前由模型服务核实整批模型的归属和公开状态。"""
    try:
        client.validate(Validation(tenant_id=tenant, bindings=[], public_model_ids=ids))
    except client.Rejected as exc:
        raise client.Unavailable("公共模型范围不符") from exc


def query_local(db: Session, owner: Owner, query: Query) -> References:
    if query.impact and not query.model_ids:
        raise client.Unavailable("影响检查缺少模型范围")
    if query.public:
        if (
            not query.impact or owner == "memory"
            or query.history or query.workspace_ids
        ):
            raise client.Unavailable("公共模型范围只用于指定模型的影响检查")
        verify_public(query.tenant_id, query.model_ids)
    if owner != "identity" and not query.public:
        if not query.workspace_ids:
            raise client.Unavailable("缺少空间范围")
        scopes = client.resolve(
            query.workspace_ids, embedding_tenant=query.tenant_id if owner == "memory" and not query.history else None,
        )
        if any(scope.tenant_id != query.tenant_id for scope in scopes.values()):
            raise client.Unavailable("空间与租户不匹配")
    elif owner == "identity" and query.workspace_ids:
        raise client.Unavailable("空间范围由身份服务确定")
    _lock(
        db, owner, query.tenant_id, writing=False,
        model_ids=query.model_ids if query.public else (),
    )
    src = Source(db, owner, query)
    if owner == "memory":
        memory.read(src, scopes)
    else:
        _READ[owner](src)
    if src.data.invalid:
        raise client.Unavailable("存在无法解析的引用")
    return src.data


def check_write(
    db: Session, table: str, ids: Sequence[UUID], deleting: bool, restored: Sequence[UUID]
) -> None:
    owner, sql = _SPACE[table]
    spaces = list({value for value in db.scalars(text(sql), {"ids": list(ids)}) if value})
    if not spaces:
        return
    scopes = identity.resolve_local(db, spaces) if owner == "identity" else client.resolve(spaces)
    tenants = defaultdict(list)
    for space, scope in scopes.items():
        active = tenants[scope.tenant_id]
        if scope.active:
            active.append(space)
    for tenant in sorted(tenants):
        active = tenants[tenant]
        query = Query(tenant_id=tenant, workspace_ids=[] if owner == "identity" else active)
        src = Source(db, owner, query, table, ids)
        if not deleting and active:
            _READ[owner](src)
        if src.data.invalid:
            raise client.Rejected("无法确认模型引用")
        _lock(db, owner, tenant, writing=True, model_ids=[r.model_id for r in src.data.bindings])
        # 恢复空间时即使空间自身没有引用，也要重新核对子对象。
        restored_spaces = list(set(active).intersection(restored))
        if src.data.bindings or restored_spaces:
            client.validate(
                Validation(tenant_id=tenant, bindings=src.data.bindings, restored=restored_spaces)
            )
