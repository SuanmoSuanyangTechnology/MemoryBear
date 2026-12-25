"""模型引用查询和选型的内部请求。缺少任一来源时不能推断引用为空。"""

import asyncio
import os
from pathlib import Path
from uuid import UUID

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy.util.concurrency import await_only, in_greenlet

from .community import DOMAIN_URLS, Host
from .community import load as load_community_host
from .contracts import (
    Apps,
    AppSpaces,
    Checked,
    ModelCandidates,
    ModelLookup,
    PlatformApps,
    PlatformModel,
    Query,
    References,
    Resolve,
    Validation,
    WorkspaceScope,
)

PREFIX = "/internal/v1/model-references"
_HEADER = "X-Internal-Token"
community_host: Host | None = None
_URLS = {
    "identity": (DOMAIN_URLS["identity"], "http://identity-service:8001"),
    "application": (DOMAIN_URLS["application"], "http://application-service:8080"),
    "knowledge": (DOMAIN_URLS["knowledge"], "http://mem-knowledge:8080"),
    "memory": ("MEMORY_PROFILE_BASE_URL", "http://mem-profile:8080"),
    "model": ("MODEL_SERVICE_BASE_URL", "http://model-service:8080"),
}


class Unavailable(Exception):
    """引用来源不可核实。"""


class Rejected(Exception):
    """模型已变化或不可用。"""


async def activate(host: Host | None) -> None:
    """启动时校验本进程的凭据，校验失败不能切换到共享令牌。"""
    global community_host
    if host is not None:
        await asyncio.to_thread(host.initialize)
    community_host = host


def activate_worker(role: str, *, mode: str, root: Path, auth_mode: str = "direct") -> None:
    """社区合并、混合部署的 Worker 只识别宿主，不加载引用凭据，避免回退到共享令牌。"""
    global community_host
    try:
        community_host = (
            load_community_host(role, mode=mode, root=root) if auth_mode == "direct" else None
        )
    except (OSError, RuntimeError) as exc:
        # Celery 会吞掉信号中的普通异常，配置错误时必须阻止 Worker 消费。
        raise SystemExit("模型引用部署配置无效") from exc


def internal_token() -> str:
    """与 memory-enterprise 共用部署级服务凭据，兼容旧名称，不接受应用或语音专用令牌。"""
    return os.getenv("MEMORY_INTERNAL_TOKEN", "").strip() or os.getenv(
        "MEMORY_ENTERPRISE_TOKEN", ""
    ).strip()


def _post(owner: str, action: str, body: BaseModel) -> object:
    key, default = _URLS[owner]
    if community_host is None:
        token = internal_token()
    elif community_host.owner(owner) == "api":
        key, default = "MODEL_REFERENCE_API_BASE_URL", "http://127.0.0.1:8000"
        action = f"{owner}/{action}"
        token = community_host.token("api")
    else:
        if owner == "memory":
            default = "http://127.0.0.1:8083"
        elif owner == "model":
            default = "http://127.0.0.1:8080"
        token = community_host.token(owner)
    if not token:
        raise Unavailable("未配置内部服务凭据")
    url = (os.getenv(key) or default).rstrip("/") + PREFIX + "/" + action
    try:
        with httpx.Client(timeout=5, trust_env=False, follow_redirects=False) as client:
            response = client.post(url, json=body.model_dump(mode="json"), headers={_HEADER: token})
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise Unavailable(f"{owner} 模型引用接口不可用") from exc


def _call(owner: str, action: str, body: BaseModel) -> object:
    # SQLAlchemy AsyncSession 的同步部分运行在 greenlet 中，网络等待移出事件循环。
    if in_greenlet():
        return await_only(asyncio.to_thread(_post, owner, action, body))
    return _post(owner, action, body)


def workspace_scopes(
    ids: list[UUID], *, embedding_tenant: UUID | None = None,
) -> dict[UUID, WorkspaceScope | None]:
    try:
        raw = _call("identity", "resolve", Resolve(
            workspace_ids=ids, include_embedding=embedding_tenant is not None, tenant_id=embedding_tenant,
        ))
        result = TypeAdapter(dict[UUID, WorkspaceScope | None]).validate_python(raw)
    except ValidationError as exc:
        raise Unavailable("空间归属响应无效") from exc
    if result.keys() != set(ids):
        raise Unavailable("空间归属不完整")
    return result


def resolve(ids: list[UUID], *, embedding_tenant: UUID | None = None) -> dict[UUID, WorkspaceScope]:
    scopes = workspace_scopes(ids, embedding_tenant=embedding_tenant)
    if None in scopes.values():
        raise Unavailable("无法核实空间归属")
    return {wid: scope for wid, scope in scopes.items() if scope is not None}


def active_tenant(workspace_id: UUID) -> UUID | None:
    scope = workspace_scopes([workspace_id])[workspace_id]
    return scope.tenant_id if scope is not None and scope.active else None


def verified_workspace(
    tenant_id: UUID, workspace_id: UUID | None, app_id: UUID | None
) -> UUID | None:
    """核实平台用量的资源归属，租户只取自可信调用身份。"""
    if app_id is None:
        if workspace_id is None or active_tenant(workspace_id) != tenant_id:
            return None
        return workspace_id
    try:
        body = Apps(tenant_id=tenant_id, app_ids=[app_id])
        data = AppSpaces.model_validate(_call("application", "app-spaces", body))
    except ValidationError as exc:
        raise Unavailable("应用归属响应无效") from exc
    if data.tenant_id != tenant_id or data.workspaces.keys() != {app_id}:
        raise Unavailable("应用归属范围不一致")
    actual = data.workspaces[app_id]
    return actual if workspace_id is None or workspace_id == actual else None


def verify_public(tenant: UUID, ids: list[UUID]) -> None:
    """放宽空间过滤前由模型服务核实整批模型的归属和公开状态。"""
    body = Validation(tenant_id=tenant, public_model_ids=ids)
    try:
        result = Checked.model_validate(_call("model", "validate", body))
    except ValidationError as exc:
        raise Unavailable("模型校验未完成") from exc
    if result.tenant_id != tenant:
        raise Unavailable("模型校验租户不一致")


def _read(owner: str, query: Query) -> References:
    try:
        data = References.model_validate(_call(owner, "query", query))
    except ValidationError as exc:
        raise Unavailable("模型引用响应不完整") from exc
    required = set()
    if query.history:
        required.add("prior")
    if query.impact:
        required.add("impacts")
    if not required.issubset(data.model_fields_set) or data.invalid:
        raise Unavailable("引用检查未完成")
    scope = set(data.workspace_ids)
    if (
        data.tenant_id != query.tenant_id
        or data.owner != owner
        or (owner != "identity" and scope != set(query.workspace_ids))
        or any(
            b.workspace_id not in scope
            and not (owner == "identity" and b.source == "workspace_default_model_presets")
            for b in data.bindings
        )
    ):
        raise Unavailable("模型引用范围不一致")
    return data


def platform_apps(tenant_id: UUID, model_id: UUID) -> list[str]:
    body = PlatformModel(tenant_id=tenant_id, model_id=model_id)
    try:
        data = PlatformApps.model_validate(_call("application", "platform-apps", body))
    except ValidationError as exc:
        raise Unavailable("公共模型引用响应不完整") from exc
    if data.tenant_id != tenant_id or data.model_id != model_id:
        raise Unavailable("公共模型引用范围不一致")
    return data.names


def collect(query: Query) -> References:
    result = _read("identity", query)
    if not result.workspace_ids and not (query.public and query.impact):
        return result
    scope = query.model_copy(update={"workspace_ids": result.workspace_ids})
    owners = ("application", "knowledge") if query.impact else ("application", "knowledge", "memory")
    for owner in owners:
        data = _read(owner, scope)
        result.bindings.extend(data.bindings)
        result.impacts.extend(data.impacts)
    return result


def model_candidates(
    tenant_id: UUID, ids: list[UUID], names: list[str], *, platform: bool = False,
) -> ModelCandidates:
    """按批次取得导入候选或平台预取元数据，调用方不查询模型渠道表。"""
    body = ModelLookup(tenant_id=tenant_id, model_ids=ids, names=names, platform=platform)
    try:
        result = ModelCandidates.model_validate(_call("model", "candidates", body))
    except ValidationError as exc:
        raise Unavailable("模型候选响应不完整") from exc
    if result.tenant_id != body.tenant_id or any(
        row.id not in ids and row.name not in names for row in result.models
    ):
        raise Unavailable("模型候选范围不一致")
    return result
