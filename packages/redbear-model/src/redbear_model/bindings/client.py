"""模型服务、业务写入和迁移工具共用的内部请求。缺少任一来源时不能推断引用为空。"""

import asyncio
import os
from uuid import UUID

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy.util.concurrency import await_only, in_greenlet

from .contracts import (
    Apps,
    AppSpaces,
    Checked,
    EmbeddingModels,
    EmbeddingSelection,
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
_URLS = {
    "identity": ("IDENTITY_SERVICE_BASE_URL", "http://identity-service:8001"),
    "application": ("APPLICATION_SERVICE_BASE_URL", "http://application-service:8080"),
    "knowledge": ("MEM_KNOWLEDGE_BASE_URL", "http://mem-knowledge:8080"),
    "memory": ("MEMORY_PROFILE_BASE_URL", "http://mem-profile:8080"),
    "model": ("MODEL_SERVICE_BASE_URL", "http://model-service:8080"),
}


class Unavailable(Exception):
    """引用来源不可核实。"""


class Rejected(Exception):
    """模型已变化、不可用或正在切换。"""


def internal_token() -> str:
    """与 memory-enterprise 共用部署级服务凭据，兼容旧名称，不接受应用或语音专用令牌。"""
    return os.getenv("MEMORY_INTERNAL_TOKEN", "").strip() or os.getenv(
        "MEMORY_ENTERPRISE_TOKEN", ""
    ).strip()


def _post(owner: str, action: str, body: BaseModel) -> object:
    key, default = _URLS[owner]
    token = internal_token()
    if not token:
        raise Unavailable("未配置内部服务凭据")
    url = (os.getenv(key) or default).rstrip("/") + PREFIX + "/" + action
    try:
        with httpx.Client(timeout=5, trust_env=False, follow_redirects=False) as client:
            response = client.post(url, json=body.model_dump(mode="json"), headers={_HEADER: token})
            if response.status_code == 409 and action in {"validate", "embedding-models"}:
                raise Rejected("模型已变化或正在切换，请刷新后重试")
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise Unavailable(f"{owner} 模型引用接口不可用") from exc


def _call(owner: str, action: str, body: BaseModel) -> object:
    # SQLAlchemy AsyncSession 的同步部分运行在 greenlet 中，网络等待移出事件循环。
    if in_greenlet():
        return await_only(asyncio.to_thread(_post, owner, action, body))
    return _post(owner, action, body)


def workspace_scopes(ids: list[UUID]) -> dict[UUID, WorkspaceScope | None]:
    try:
        raw = _call("identity", "resolve", Resolve(workspace_ids=ids))
        result = TypeAdapter(dict[UUID, WorkspaceScope | None]).validate_python(raw)
    except ValidationError as exc:
        raise Unavailable("空间归属响应无效") from exc
    if result.keys() != set(ids):
        raise Unavailable("空间归属不完整")
    return result


def resolve(ids: list[UUID]) -> dict[UUID, WorkspaceScope]:
    scopes = workspace_scopes(ids)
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


async def embedding_switch(
    tenant_id: UUID, old: UUID | None, new: UUID | None, *, omit_deprecated: bool = False,
) -> tuple[str | None, str | None, bool]:
    """一次获取切换两侧的可见配置，响应缺项、串租或协议异常时阻止切换。"""
    ids = list(dict.fromkeys(mid for mid in (old, new) if mid is not None))
    if not ids:
        return None, None, False
    body = EmbeddingSelection(tenant_id=tenant_id, model_ids=ids)
    try:
        result = EmbeddingModels.model_validate(
            await asyncio.to_thread(_post, "model", "embedding-models", body)
        )
    except ValidationError as exc:
        raise Unavailable("切换模型响应无效") from exc
    if result.tenant_id != tenant_id or result.models.keys() != set(ids):
        raise Unavailable("切换模型响应范围不完整")

    def name(mid: UUID | None) -> str | None:
        if mid is None or (omit_deprecated and result.models[mid].deprecated):
            return None
        return result.models[mid].name

    return name(old), name(new), any(row.protected for row in result.models.values())


def validate(body: Validation) -> None:
    try:
        result = Checked.model_validate(_call("model", "validate", body))
    except ValidationError as exc:
        raise Unavailable("模型校验未完成") from exc
    if result.tenant_id != body.tenant_id:
        raise Unavailable("模型校验租户不一致")


def _read(owner: str, query: Query) -> References:
    try:
        data = References.model_validate(_call(owner, "query", query))
    except ValidationError as exc:
        raise Unavailable("模型引用响应不完整") from exc
    required = set()
    if query.preview:
        required.update(("locations", "indexes", "invalid"))
    if query.history:
        required.add("prior")
    if query.impact:
        required.add("impacts")
    if not required.issubset(data.model_fields_set) or (data.invalid and not query.preview):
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


def children(query: Query) -> list[References]:
    if query.impact:
        return [_read("application", query), _read("knowledge", query)]
    owners = ("knowledge", "memory") if query.history else ("application", "knowledge", "memory")
    return [_read(owner, query) for owner in owners]


def collect(query: Query) -> References:
    result = _read("identity", query)
    if not result.workspace_ids and not (query.public and query.impact):
        return result
    scope = query.model_copy(update={"workspace_ids": result.workspace_ids})
    for data in children(scope):
        result.bindings.extend(data.bindings)
        result.prior.extend(data.prior)
        result.impacts.extend(data.impacts)
        result.indexes.update(data.indexes)
        result.invalid.extend(data.invalid)
        for mid, locations in data.locations.items():
            result.locations.setdefault(mid, []).extend(locations)
    return result
