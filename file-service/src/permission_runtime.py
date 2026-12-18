"""Conditional download permission for workbench report attachments only."""
from __future__ import annotations

import logging
from uuid import UUID

from fastapi import Request
from mem_permission import runtime
from mem_permission.enforcement import require_tenant_action
from mem_permission.providers import DatabaseGrantsProvider, configure_provider
from sqlalchemy import Boolean, Column, String, Uuid, create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from .auth import Principal, authenticate_storage
from .config import settings
from .errors import BizCode, BusinessException


class _IdentityRead(DeclarativeBase):
    pass


class _User(_IdentityRead):
    __tablename__ = 'users'
    id = Column(Uuid, primary_key=True)
    tenant_id = Column(Uuid)
    is_active = Column(Boolean)
    is_superuser = Column(Boolean)


class _Member(_IdentityRead):
    __tablename__ = 'workspace_members'
    user_id = Column(Uuid, primary_key=True)
    workspace_id = Column(Uuid, primary_key=True)
    role = Column(String)
    is_active = Column(Boolean)


_Session = sessionmaker(create_engine(settings.database_url_sync, pool_pre_ping=True))


def _get_db():
    with _Session() as session:
        yield session


def _report_owner(file_id: UUID):
    with _Session() as db:
        # Community installations do not ship the workbench tables. Never
        # swallow a database error as if this were an ordinary file.
        if not inspect(db.connection()).has_table('prompt_optimization_reports'):
            return None
        return db.execute(text(
            'SELECT r.tenant_id, t.workspace_id FROM prompt_optimization_reports r '
            'LEFT JOIN prompt_tasks t ON t.id = r.task_id AND t.tenant_id = r.tenant_id '
            'WHERE r.report_file_id = :file_id'
        ), {'file_id': str(file_id)}).one_or_none()


def _user(principal: Principal, db: Session) -> _User:
    try:
        actor = UUID(principal.user_id)
        tenant = UUID(principal.tenant_id)
        workspace = UUID(principal.workspace_id) if principal.workspace_id else None
    except ValueError as exc:
        raise BusinessException('Invalid identity', BizCode.UNAUTHORIZED, 401) from exc
    user = db.query(_User).filter_by(id=actor, tenant_id=tenant, is_active=True).first()
    if user is None:
        raise BusinessException('Invalid identity', BizCode.UNAUTHORIZED, 401)
    user.current_workspace_id = workspace
    return user


_provider = DatabaseGrantsProvider()
runtime.configure(get_db=_get_db, get_current_user=_user, workspace_member_model=_Member,
                  service='file-service', logger=logging.getLogger(__name__), grants_provider=_provider)
configure_provider(_provider)
_download = require_tenant_action('business.prompt_tuning', 'download')


def _check(request: Request, principal: Principal) -> None:
    # The shared dependency uses synchronous ORM reads and no async guards.
    import asyncio
    with _Session() as db:
        asyncio.run(_download(request, _user(principal, db), db))


async def require_report_download(request: Request, file_id: UUID) -> bool:
    owner = await run_in_threadpool(_report_owner, file_id)
    if owner is None:
        return False
    if not getattr(request.state, 'principal', None):
        await authenticate_storage(request)
    principal = request.state.principal
    if (str(owner.tenant_id) != principal.tenant_id or not owner.workspace_id
            or str(owner.workspace_id) != principal.workspace_id):
        raise BusinessException('The file does not exist', BizCode.NOT_FOUND, 404)
    if request.headers.get('x-api-key-id'):
        raise BusinessException('Tenant identity required', BizCode.FORBIDDEN, 403)
    await run_in_threadpool(_check, request, principal)
    return True


require_report_download.__permission_spec__ = _download.__permission_spec__


async def is_report(file_id: UUID) -> bool:
    return await run_in_threadpool(_report_owner, file_id) is not None
