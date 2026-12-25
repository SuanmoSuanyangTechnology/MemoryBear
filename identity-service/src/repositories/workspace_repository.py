"""Workspace reads/writes for the management plane (sync, host-compatible).

Task 10 seeds the invite-binding needs of the login path; Task 12 appends the
full workspace/member/invite surface. Guard reads live in ``management``.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from redbear_model.binding_writes import check_model_write
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from src.core.datetime_utils import utcnow_naive
from src.models.model_reference_model import ModelBase, ModelConfig
from src.models.user_model import User
from src.models.workspace_model import (
    InviteStatus,
    Workspace,
    WorkspaceDefaultModelPreset,
    WorkspaceInvite,
    WorkspaceMember,
    WorkspaceRole,
)
from src.repositories.end_user_repository import mark_grace_period_for_expired_users
from src.schemas.workspace_schema import WorkspaceCreate, WorkspaceInviteCreate

logger = logging.getLogger(__name__)

_DEFAULT_PRESET_KEY = "default"
_RETENTION_GRACE_PERIOD_DAYS = 3


def current_workspace_query(user: User):
    """优先保留有效的当前空间，否则只取最近更新的一个有效空间。"""
    eligible = select(Workspace.id).where(
        Workspace.tenant_id == user.tenant_id, Workspace.is_active.is_(True)
    )
    if not user.is_superuser:
        eligible = eligible.join(
            WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id
        ).where(WorkspaceMember.user_id == user.id, WorkspaceMember.is_active.is_(True))

    current = user.current_workspace_id
    if current is not None:
        eligible = eligible.order_by((Workspace.id == current).desc())
    return eligible.order_by(Workspace.updated_at.desc(), Workspace.id).limit(1)


def resolve_current_workspace_id(db: Session, user: User) -> uuid.UUID | None:
    return db.scalar(current_workspace_query(user))


def get_workspaces_by_user(db: Session, user_id: uuid.UUID) -> list[Workspace]:
    """Host semantics: superusers see every active workspace of the tenant."""

    user = db.get(User, user_id)
    if user is None:
        return []

    stmt = select(Workspace).where(Workspace.is_active.is_(True))
    if user.is_superuser:
        stmt = stmt.where(Workspace.tenant_id == user.tenant_id)
    else:
        stmt = stmt.join(
            WorkspaceMember, Workspace.id == WorkspaceMember.workspace_id
        ).where(
            WorkspaceMember.user_id == user_id,
            WorkspaceMember.is_active.is_(True),
        )
    return list(db.execute(stmt.order_by(Workspace.updated_at.desc())).scalars())


def add_member_to_workspace(
    db: Session,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    role: str = WorkspaceRole.member,
) -> WorkspaceMember:
    member = WorkspaceMember(user_id=user_id, workspace_id=workspace_id, role=role)
    db.add(member)
    db.flush()
    return member


def get_user_workspace_memberships(
    db: Session, user_id: uuid.UUID
) -> list[tuple[Workspace, WorkspaceMember]]:
    """用户的全部有效空间成员关系（空间 + 角色），供用户详情的「空间权限」用。"""

    stmt = (
        select(Workspace, WorkspaceMember)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
        .where(
            WorkspaceMember.user_id == user_id,
            WorkspaceMember.is_active.is_(True),
            Workspace.is_active.is_(True),
        )
        .order_by(Workspace.updated_at.desc())
    )
    return list(db.execute(stmt).all())


def get_active_membership(
    db: Session, user_id: uuid.UUID, workspace_id: uuid.UUID
) -> WorkspaceMember | None:
    """指定用户在指定空间下的有效成员关系；没有返回 None。"""

    return (
        db.execute(
            select(WorkspaceMember).where(
                WorkspaceMember.user_id == user_id,
                WorkspaceMember.workspace_id == workspace_id,
                WorkspaceMember.is_active.is_(True),
            )
        )
        .scalars()
        .first()
    )


def get_memberships_for_users(
    db: Session, user_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[dict[str, str]]]:
    """批量取多个用户的空间成员关系，供用户列表展示「角色 / 空间权限」。"""

    if not user_ids:
        return {}
    stmt = (
        select(
            WorkspaceMember.user_id,
            Workspace.id,
            Workspace.name,
            WorkspaceMember.role,
        )
        .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
        .where(
            WorkspaceMember.user_id.in_(user_ids),
            WorkspaceMember.is_active.is_(True),
            Workspace.is_active.is_(True),
        )
    )
    grouped: dict[uuid.UUID, list[dict[str, str]]] = {}
    for user_id, workspace_id, name, role in db.execute(stmt).all():
        grouped.setdefault(user_id, []).append(
            {"workspace_id": str(workspace_id), "name": name, "role": role}
        )
    return grouped


def get_invite_by_token_hash(db: Session, token_hash: str) -> WorkspaceInvite | None:
    return (
        db.execute(
            select(WorkspaceInvite).where(WorkspaceInvite.token_hash == token_hash)
        )
        .scalars()
        .first()
    )


def update_invite_status(
    db: Session,
    invite_id: uuid.UUID,
    status: InviteStatus,
    accepted_at: datetime | None = None,
) -> WorkspaceInvite | None:
    """Host ``WorkspaceInviteRepository.update_invite_status``（内部 commit）。"""

    invite = db.get(WorkspaceInvite, invite_id)
    if invite is None:
        return None
    invite.status = status
    if accepted_at:
        invite.accepted_at = accepted_at
    invite.updated_at = utcnow_naive()
    db.commit()
    db.refresh(invite)
    return invite


def get_default_model_preset(db: Session) -> WorkspaceDefaultModelPreset | None:
    """Host singleton preset row used to fill the six model slots."""

    return (
        db.execute(
            select(WorkspaceDefaultModelPreset)
            .where(WorkspaceDefaultModelPreset.singleton_key == _DEFAULT_PRESET_KEY)
            .limit(1)
        )
        .scalars()
        .first()
    )


@dataclass(frozen=True, slots=True)
class ModelConfigDetails:
    """Read-only view of a model config used by workspace model slots."""

    name: str
    display_name: str | None
    is_deprecated: bool


def get_model_config_details(
    db: Session, model_config_ids: Iterable[Any], *, tenant_id: uuid.UUID
) -> dict[uuid.UUID, ModelConfigDetails]:
    """Read model names and ``model_bases.is_deprecated`` for config ids.

    The model tables are mirror-mapped as read-only ORM models (model-service
    owns their schema). Only configs visible to ``tenant_id`` are returned:
    the tenant's own configs plus public SpeedBear configs, matching the
    model-service accessible-model rule. Returns details keyed by canonical
    ``uuid.UUID`` so callers share one key format; ids that are empty,
    malformed, invisible or no longer present are omitted, so callers default
    them to absent / not deprecated. A config with a NULL ``model_id`` (or no
    matching base row) joins to ``NULL`` and is likewise treated as not
    deprecated.
    """

    canonical_ids: set[uuid.UUID] = set()
    for raw in model_config_ids:
        if not raw:
            continue
        try:
            canonical_ids.add(uuid.UUID(str(raw)))
        except (TypeError, ValueError):
            continue
    if not canonical_ids:
        return {}
    rows = db.execute(
        select(
            ModelConfig.id,
            ModelConfig.name,
            ModelConfig.display_name,
            ModelBase.is_deprecated,
        )
        .select_from(ModelConfig)
        .outerjoin(ModelBase, ModelBase.id == ModelConfig.model_id)
        .where(
            ModelConfig.id.in_(sorted(canonical_ids)),
            or_(
                ModelConfig.tenant_id == tenant_id,
                and_(
                    ModelConfig.provider == "speedbear",
                    ModelConfig.is_public.is_(True),
                ),
            ),
        )
    ).all()
    return {
        model_config_id: ModelConfigDetails(
            name=model_name,
            display_name=display_name,
            is_deprecated=bool(is_deprecated),
        )
        for model_config_id, model_name, display_name, is_deprecated in rows
    }


def create_workspace(
    db: Session, *, workspace: WorkspaceCreate, tenant_id: uuid.UUID
) -> Workspace:
    """Host ``create_workspace``: insert + flush; the caller owns the commit."""

    new_workspace = Workspace(
        name=workspace.name,
        description=workspace.description,
        icon=workspace.icon,
        iconType=workspace.iconType,
        storage_type=workspace.storage_type or "neo4j",
        tenant_id=tenant_id,
        is_default_config=workspace.is_default_config,
        llm=workspace.llm,
        embedding=workspace.embedding,
        rerank=workspace.rerank,
        vision=workspace.vision,
        audio=workspace.audio,
        video=workspace.video,
        default_model_notice_pending=False,
    )
    db.add(new_workspace)
    db.flush()
    check_workspace_bindings(db, new_workspace.id)
    return new_workspace


def check_workspace_bindings(db: Session, workspace_id: uuid.UUID) -> None:
    """创建、切换及补偿恢复都在当前空间事务内调用模型校验接口。"""
    check_model_write(db, "workspaces", [workspace_id])


def get_workspaces_by_name(
    db: Session, *, tenant_id: uuid.UUID, name: str
) -> list[Workspace]:
    """Host duplicate-name lookup: tenant + name + active."""

    return (
        db.execute(
            select(Workspace).where(
                Workspace.tenant_id == tenant_id,
                Workspace.name == name,
                Workspace.is_active.is_(True),
            )
        )
        .scalars()
        .all()
    )


def get_workspace_retention_days(db: Session, workspace_id: uuid.UUID) -> int | None:
    return db.scalar(
        select(Workspace.retention_days).where(Workspace.id == workspace_id)
    )


def update_workspace_retention_days(
    db: Session, workspace_id: uuid.UUID, retention_days: int | None
) -> int | None:
    """Host semantics: row lock, grace marking on shrink/first set, single commit."""

    try:
        workspace = (
            db.execute(
                select(Workspace)
                .where(Workspace.id == workspace_id)
                .with_for_update()
            )
            .scalars()
            .first()
        )
        if workspace is None:
            raise ValueError(f"Workspace not found: {workspace_id}")

        previous_retention_days = workspace.retention_days
        workspace.retention_days = retention_days
        if retention_days is not None and (
            previous_retention_days is None or retention_days < previous_retention_days
        ):
            reference_time = utcnow_naive()
            mark_grace_period_for_expired_users(
                db,
                workspace_id=workspace_id,
                retention_days=retention_days,
                grace_period_until=reference_time
                + timedelta(days=_RETENTION_GRACE_PERIOD_DAYS),
                reference_time=reference_time,
            )

        db.commit()
        db.refresh(workspace)
        return workspace.retention_days
    except Exception as exc:
        logger.error("更新工作空间保留天数失败: workspace_id=%s - %s", workspace_id, exc)
        db.rollback()
        raise


def get_members_by_workspace(
    db: Session, workspace_id: uuid.UUID
) -> list[tuple[WorkspaceMember, User]]:
    """Host join: active members with active users (identity models avoid relations)."""

    stmt = (
        select(WorkspaceMember, User)
        .join(User, WorkspaceMember.user_id == User.id)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.is_active.is_(True),
            User.is_active.is_(True),
        )
    )
    return db.execute(stmt).all()


def get_member_by_id(
    db: Session, member_id: uuid.UUID
) -> tuple[WorkspaceMember, User] | None:
    """Host join: active member with active user only."""

    stmt = (
        select(WorkspaceMember, User)
        .join(User, WorkspaceMember.user_id == User.id)
        .where(
            WorkspaceMember.id == member_id,
            WorkspaceMember.is_active.is_(True),
            User.is_active.is_(True),
        )
    )
    return db.execute(stmt).first()


def get_member_row_by_id(
    db: Session, member_id: uuid.UUID
) -> tuple[WorkspaceMember, User] | None:
    """按成员 id 取行，**不**过滤 is_active。

    移除成员要用它：已移出（is_active=False）或账号已被停用的行仍然查得到，
    才能做幂等判断和「成员不存在」与「空间不存在」的错误区分。
    """

    stmt = (
        select(WorkspaceMember, User)
        .join(User, WorkspaceMember.user_id == User.id)
        .where(WorkspaceMember.id == member_id)
    )
    return db.execute(stmt).first()


def update_member_role_by_id(
    db: Session, member_id: uuid.UUID, role: str
) -> WorkspaceMember | None:
    """Host semantics: internal commit per member update."""

    member = (
        db.execute(select(WorkspaceMember).where(WorkspaceMember.id == member_id))
        .scalars()
        .first()
    )
    if member is None:
        return None
    member.role = role
    db.commit()
    db.refresh(member)
    return member


def count_user_active_memberships_excluding(
    db: Session, user_id: uuid.UUID, excluded_workspace_id: uuid.UUID
) -> int:
    stmt = (
        select(func.count())
        .select_from(WorkspaceMember)
        .where(
            WorkspaceMember.user_id == user_id,
            WorkspaceMember.workspace_id != excluded_workspace_id,
            WorkspaceMember.is_active.is_(True),
        )
    )
    return db.execute(stmt).scalar_one()


def get_pending_invite_by_email_and_workspace(
    db: Session, email: str, workspace_id: uuid.UUID
) -> WorkspaceInvite | None:
    stmt = select(WorkspaceInvite).where(
        WorkspaceInvite.email == email,
        WorkspaceInvite.workspace_id == workspace_id,
        WorkspaceInvite.status == InviteStatus.pending,
    )
    return db.execute(stmt).scalars().first()


def create_invite(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    invite_data: WorkspaceInviteCreate,
    token_hash: str,
    created_by_user_id: uuid.UUID,
) -> WorkspaceInvite:
    """Host ``WorkspaceInviteRepository.create_invite``（内部 commit）。"""

    invite = WorkspaceInvite(
        workspace_id=workspace_id,
        email=invite_data.email,
        role=invite_data.role,
        token_hash=token_hash,
        status=InviteStatus.pending,
        expires_at=utcnow_naive() + timedelta(days=invite_data.expires_in_days),
        created_by_user_id=created_by_user_id,
    )
    db.add(invite)
    db.commit()
    db.refresh(invite)
    return invite


def get_workspace_invites(
    db: Session,
    workspace_id: uuid.UUID,
    *,
    status: InviteStatus | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[WorkspaceInvite]:
    stmt = select(WorkspaceInvite).where(WorkspaceInvite.workspace_id == workspace_id)
    if status is not None:
        stmt = stmt.where(WorkspaceInvite.status == status)
    stmt = stmt.order_by(WorkspaceInvite.created_at.desc()).offset(offset).limit(limit)
    return db.execute(stmt).scalars().all()


def revoke_invite(db: Session, invite_id: uuid.UUID) -> WorkspaceInvite | None:
    """Host quirk kept verbatim: revocation commits before the caller checks
    workspace ownership, so a mismatched revoke still persists."""

    return update_invite_status(db, invite_id, InviteStatus.revoked)
