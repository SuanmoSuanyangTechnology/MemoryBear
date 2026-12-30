"""知识库租户权限依赖：导入时完成宿主装配并导出知识库专用入口。"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, Request
from mem_permission.enforcement import (
    PERMISSION_SPEC_ATTR,
    exempt,
    release_permission_session,
    require_tenant_action,
    require_tenant_menu,
    require_tenant_read,
)

from ..permission_runtime import (
    configure_permission_runtime,
    get_permission_db,
    get_permission_user,
)
from .dependencies import get_optional_principal, get_source
from .schemas.chunk import KnowledgeRetrievalSource
from .schemas.knowledge_share import KnowledgeShareStatusPatch

configure_permission_runtime()

KNOWLEDGE_MENU = "business.knowledge"
KNOWLEDGE_READ = require_tenant_menu(KNOWLEDGE_MENU)
KNOWLEDGE_SELECTION = require_tenant_read(
    (KNOWLEDGE_MENU, None, None), ("business.application", None, None)
)


def require_knowledge_action(action_code: str):
    return require_tenant_action(KNOWLEDGE_MENU, action_code)


_share_actions = {1: "share", 2: "unshare"}
_update_actions = {
    action: require_knowledge_action(action)
    for action in ("save_config", "share", "unshare", "rebuild_graph")
}


async def require_share_status(
    request: Request,
    body: KnowledgeShareStatusPatch,
    identity: Annotated[Any, Depends(get_permission_user)],
    db: Annotated[Any, Depends(get_permission_db)],
) -> KnowledgeShareStatusPatch:
    action = _share_actions[body.status]
    await _update_actions[action](request, current_identity=identity, db=db)
    return body


setattr(require_share_status, PERMISSION_SPEC_ATTR, {
    **_update_actions["share"].__permission_spec__,
    "alternatives": ((KNOWLEDGE_MENU, None, "unshare"),),
})


def knowledge_update_guard(*, allow_share: bool):
    async def dependency(
        request: Request,
        identity=Depends(get_permission_user),
        db=Depends(get_permission_db),
    ):
        async def authorize(plan=None):
            status = plan.shared_status if allow_share and plan is not None else None
            action = _share_actions.get(status, "save_config")
            await _update_actions[action](request, current_identity=identity, db=db)
            if plan is not None and plan.enables_graph:
                await _update_actions["rebuild_graph"](request, current_identity=identity, db=db)

        return authorize

    # List potential actions for startup reconciliation only; no OR fallback at runtime.
    actions = ("share", "unshare", "rebuild_graph") if allow_share else ("rebuild_graph",)
    dependency.__permission_spec__ = {
        **_update_actions["save_config"].__permission_spec__,
        "alternatives": tuple((KNOWLEDGE_MENU, None, action) for action in actions),
    }
    return dependency


_retrieval_action = require_tenant_action(KNOWLEDGE_MENU, "test")
_download_action = require_tenant_action(KNOWLEDGE_MENU, "download")
_INTERNAL_RUNTIME_SOURCES = frozenset(
    {
        KnowledgeRetrievalSource.AGENT,
        KnowledgeRetrievalSource.WORKFLOW,
        KnowledgeRetrievalSource.DRAFT,
        KnowledgeRetrievalSource.SANDBOX,
        KnowledgeRetrievalSource.SHARED_CHAT,
    }
)


async def require_knowledge_retrieval_policy(
    request: Request,
    source=Depends(get_source),
    identity=Depends(get_permission_user),
    db=Depends(get_permission_db),
):
    """策略预加载只读；内部检索沿用原有来源规则。"""
    if source in _INTERNAL_RUNTIME_SOURCES:
        await release_permission_session(db)
        return identity
    return await KNOWLEDGE_READ(request, current_identity=identity, db=db)


require_knowledge_retrieval_policy.__permission_spec__ = KNOWLEDGE_READ.__permission_spec__


async def require_knowledge_retrieval(
    request: Request,
    source=Depends(get_source),
    identity=Depends(get_permission_user),
    db=Depends(get_permission_db),
):
    """应用运行时内部检索不受知识库菜单约束；管理端召回测试校验 test 按钮。"""

    if source in _INTERNAL_RUNTIME_SOURCES:
        await release_permission_session(db)
        return identity
    return await _retrieval_action(
        request,
        current_identity=identity,
        db=db,
    )


require_knowledge_retrieval.__permission_spec__ = getattr(
    _retrieval_action,
    "__permission_spec__",
    None,
)


async def require_knowledge_optional_download(
    request: Request,
    principal=Depends(get_optional_principal),
    source=Depends(get_source),
    db=Depends(get_permission_db),
):
    """匿名能力 URL 保持公开；应用引用内部流式下载不校验；管理端下载校验 download 按钮。"""

    if principal is None or source in _INTERNAL_RUNTIME_SOURCES:
        return None
    identity = await get_permission_user(principal, db)
    return await _download_action(
        request,
        current_identity=identity,
        db=db,
    )


require_knowledge_optional_download.__permission_spec__ = getattr(
    _download_action,
    "__permission_spec__",
    None,
)


def qa_additional_action(action: str):
    """主操作在路由上必验，涉及覆盖或改变启停状态时再校验对应动作。"""
    required = require_knowledge_action(action)

    async def dependency(
        request: Request,
        identity: Annotated[Any, Depends(get_permission_user)],
        db: Annotated[Any, Depends(get_permission_db)],
    ):
        async def authorize():
            await required(request, current_identity=identity, db=db)

        return authorize

    dependency.__permission_spec__ = required.__permission_spec__
    return dependency


__all__ = [
    "KNOWLEDGE_MENU",
    "qa_additional_action",
    "KNOWLEDGE_READ",
    "exempt",
    "require_knowledge_action",
    "require_knowledge_optional_download",
    "require_knowledge_retrieval",
]
