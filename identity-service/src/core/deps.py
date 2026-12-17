"""Management-plane auth dependencies (sync, host wire-compatible).

Migrated management routes resolve their principal through these helpers.
They are synchronous on purpose: the management plane uses the sync engine
(sync session for management, async for the runtime plane), so the routes are
plain ``def`` handlers. The host's async variants serve the SSE runtime path
and are intentionally not ported.
"""

from __future__ import annotations

import inspect
import typing
import uuid
from collections.abc import Callable
from datetime import datetime
from functools import wraps

from error_core.codes import BizCode
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from sqlalchemy.orm import Session

from src.config import settings
from src.core.datetime_utils import UTC
from src.core.exceptions import BusinessException
from src.core.security import get_token_id
from src.db import get_db, get_db_context
from src.models.tenant_model import Tenants
from src.models.user_model import User
from src.models.workspace_model import Workspace
from src.repositories import management, workspace_repository
from src.services.session_service import SessionService

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")

_AUTH_CHALLENGE_HEADERS = {"WWW-Authenticate": "Bearer"}


def _auth_exception(message: str, code: BizCode) -> BusinessException:
    """401 carrying the bearer challenge, exactly as the host emitted it."""

    return BusinessException(
        message,
        code,
        context={"headers": dict(_AUTH_CHALLENGE_HEADERS)},
    )


def _resolve_current_workspace(db: Session, user: User) -> None:
    """把失效或为空的 current_workspace_id 解析到一个有效空间。

    管理面所有接口都经 get_current_user 取当前用户，空格指针在这里统一校正，
    避免各条写路径（移除成员、分配空间、新建用户等）漏维护字段时，
    cur_workspace_access_guard 等读库字段的接口报 1002。
    """

    if user.is_superuser:
        workspaces = workspace_repository.get_workspaces_by_user(db, user.id)
        if not workspaces:
            return
        if user.current_workspace_id not in {w.id for w in workspaces}:
            user.current_workspace_id = workspaces[0].id
        return

    memberships = workspace_repository.get_user_workspace_memberships(db, user.id)
    if not memberships:
        return
    valid_ids = {workspace.id for workspace, _ in memberships}
    if user.current_workspace_id not in valid_ids:
        user.current_workspace_id = memberships[0][0].id


def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> User:
    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM]
        )
        user_id: str | None = payload.get("sub")
        if user_id is None:
            raise _auth_exception(
                "Could not validate credentials", BizCode.TOKEN_INVALID
            )
    except JWTError as exc:
        raise _auth_exception(
            "Could not validate credentials", BizCode.TOKEN_INVALID
        ) from exc

    try:
        token_id = get_token_id(token)
        if SessionService.is_token_blacklisted(token_id):
            raise _auth_exception("Token has been revoked", BizCode.TOKEN_BLACKLISTED)

        invalidation_time_str = SessionService.get_user_token_invalidation_time(user_id)
        if invalidation_time_str:
            invalidation_time = datetime.fromisoformat(invalidation_time_str)
            issued_at = payload.get("iat")
            token_issued_at = (
                datetime.fromtimestamp(issued_at, tz=UTC) if issued_at else None
            )
            if token_issued_at and token_issued_at < invalidation_time:
                raise _auth_exception(
                    "Token was issued before the credential reset",
                    BizCode.TOKEN_BLACKLISTED,
                )
    except (HTTPException, BusinessException):
        raise
    except Exception as exc:
        raise _auth_exception(
            "Could not validate credentials", BizCode.UNAUTHORIZED
        ) from exc

    try:
        user = management.get_user_by_id(db, user_id)
        if user is None:
            raise _auth_exception("User does not exist", BizCode.USER_NO_ACCESS)
        if not user.is_active:
            raise _auth_exception("User is inactive", BizCode.USER_NO_ACCESS)
        _resolve_current_workspace(db, user)
        return user
    except BusinessException:
        raise
    except Exception as exc:
        raise _auth_exception(
            "Could not validate credentials", BizCode.UNAUTHORIZED
        ) from exc


def get_current_tenant(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Tenants:
    """The caller's tenant. The model carries no relationship, so query it."""

    try:
        tenant = (
            management.get_tenant_by_id(db, current_user.tenant_id)
            if current_user.tenant_id is not None
            else None
        )
        if tenant is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="用户没有关联的租户"
            )
        return tenant
    except HTTPException:
        raise
    except Exception as exc:
        raise BusinessException("获取租户信息失败", BizCode.INTERNAL_ERROR) from exc


def get_current_superuser(
    current_user: User = Depends(get_current_user),
) -> User:
    if not current_user.is_superuser:
        raise BusinessException("只有超级管理员才能执行此操作", BizCode.FORBIDDEN)
    return current_user


def _check_workspace_access_sync(
    db: Session, user: User, workspace_id: uuid.UUID
) -> Workspace:
    """Workspace access gate (behaviourally equal to the host policy chain)."""

    workspace = management.get_workspace_by_id(db, workspace_id)
    if not workspace:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found"
        )

    if user.is_superuser:
        if user.tenant_id == workspace.tenant_id:
            return workspace
        raise BusinessException("Forbidden", BizCode.FORBIDDEN)

    member = management.get_member_in_workspace(
        db=db, user_id=user.id, workspace_id=workspace_id
    )
    if not member:
        raise BusinessException("Forbidden", BizCode.FORBIDDEN)
    return workspace


def _rebind_wrapper_annotations(wrapper: Callable, func: Callable) -> None:
    """让 ``*from __future__ import annotations*`` 下的注解在包装器上可解析。

    ``functools.wraps`` 只拷贝 ``__wrapped__`` 与 ``__globals__``，函数签名里的
    注解仍是**字符串**。FastAPI 用 ``func.__globals__`` 求值这些 ForwardRef，而
    包装器定义在本模块，于是它拿 ``deps`` 的全局变量去解析
    ``WorkspaceUpdate`` 这类别的模块的类型，解析失败后退化成普通参数——把
    request body 错当成 query，带 body 的端点直接 422「query.xxx: 字段缺失」。
    这里把字符串注解按**原函数**的全局变量求值后写回，签名解析即可与未装饰时
    完全一致。
    """

    try:
        hints = typing.get_type_hints(func, globalns=func.__globals__, localns=None)
        signature = inspect.signature(func)
    except Exception:  # noqa: BLE001 - 解析不了就保持原状，不阻断启动
        return

    # 只改 __annotations__ 不够：inspect.signature 默认沿 __wrapped__ 取**原函数**
    # 的签名，注解仍是字符串。必须给出已解析的 __signature__ 覆盖它。
    params = [
        param.replace(annotation=hints.get(name, param.annotation))
        for name, param in signature.parameters.items()
    ]
    return_annotation = hints.get("return", signature.return_annotation)
    wrapper.__signature__ = signature.replace(
        parameters=params, return_annotation=return_annotation
    )


def workspace_access_guard(get_workspace_id_from_body: bool = False):
    """Decorator gate for endpoints taking ``workspace_id`` (or a body payload).

    The wrapped handler must accept ``db`` plus ``user`` or ``current_user``
    keyword arguments (FastAPI ``Depends`` supplies them at call time), which
    is how the host decorator found the same values in ``kwargs``.
    """

    def _decorator(func):
        @wraps(func)
        def _wrapper(*args, **kwargs):
            db: Session = kwargs.get("db")
            user: User = kwargs.get("user") or kwargs.get("current_user")

            if get_workspace_id_from_body:
                payload = kwargs.get("payload")
                if not payload or not hasattr(payload, "workspace_id"):
                    raise BusinessException(
                        "workspace_id missing in body", BizCode.MISSING_PARAMETER
                    )
                workspace_id = payload.workspace_id
            else:
                workspace_id = kwargs.get("workspace_id")
                if workspace_id is None:
                    raise BusinessException(
                        "workspace_id is required", BizCode.MISSING_PARAMETER
                    )

            _check_workspace_access_sync(db, user, workspace_id)
            return func(*args, **kwargs)

        _rebind_wrapper_annotations(_wrapper, func)
        return _wrapper

    return _decorator


def cur_workspace_access_guard():
    """Decorator gate for endpoints acting on the caller's current workspace."""

    def _decorator(func):
        @wraps(func)
        def _wrapper(*args, **kwargs):
            db: Session = kwargs.get("db")
            user: User = kwargs.get("current_user")
            workspace_id = user.current_workspace_id
            if workspace_id is None:
                raise BusinessException(
                    "workspace_id is required", BizCode.MISSING_PARAMETER
                )
            if db is not None:
                _check_workspace_access_sync(db, user, workspace_id)
            else:
                with get_db_context() as guard_db:
                    _check_workspace_access_sync(guard_db, user, workspace_id)
            return func(*args, **kwargs)

        _rebind_wrapper_annotations(_wrapper, func)
        return _wrapper

    return _decorator
