"""Application-level authorization for management and debug endpoints."""

from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app.core.error_codes import BizCode
from app.core.exceptions import BusinessException
from app.models import App, User, Workspace
from app.services.asset_release_resolver import AssetReleaseResolver


def ensure_app_access(
    db: Session,
    user: User,
    app_id: uuid.UUID,
    *,
    write: bool,
) -> App:
    """Validate application ownership before any application-side operation.

    The current workspace guard only proves that the caller can enter that
    workspace. This check additionally resolves the target application's
    workspace and tenant. Shared applications remain readable through the
    existing release resolver, while all writes require an application owned
    by the current workspace.
    """

    if user.tenant_id is None or user.current_workspace_id is None:
        raise BusinessException("应用不可访问", BizCode.WORKSPACE_NO_ACCESS)

    row = (
        db.query(App, Workspace.tenant_id)
        .join(Workspace, Workspace.id == App.workspace_id)
        .filter(
            App.id == app_id,
            App.is_active.is_(True),
            Workspace.is_active.is_(True),
        )
        .first()
    )
    if row is None:
        raise BusinessException("应用不可访问", BizCode.WORKSPACE_NO_ACCESS)

    app, app_tenant_id = row
    if app_tenant_id != user.tenant_id:
        raise BusinessException("应用不可访问", BizCode.WORKSPACE_NO_ACCESS)

    if app.workspace_id == user.current_workspace_id:
        return app

    if write or not AssetReleaseResolver(db).can_access(
        app_id=app.id,
        workspace_id=user.current_workspace_id,
        reference_tenant_id=user.tenant_id,
    ):
        raise BusinessException("应用不可访问", BizCode.WORKSPACE_NO_ACCESS)
    return app


__all__ = ["ensure_app_access"]
