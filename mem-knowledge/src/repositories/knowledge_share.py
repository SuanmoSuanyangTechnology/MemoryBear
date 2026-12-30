"""Knowledge-share repository migrated from the legacy API service."""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.query_validation import execute_list_page
from ..api.schemas.knowledge_share import KnowledgeShareCreate
from ..models.owned import Knowledge, KnowledgeShare, KnowledgeType, PermissionType
from ..models.references import Workspace
from ..utils.datetime_utils import utcnow_naive

logger = logging.getLogger(__name__)


async def get_knowledgeshares_paginated_async(
    db: AsyncSession,
    filters: list,
    page: int,
    pagesize: int,
    orderby: str | None = None,
    desc: bool = False,
) -> tuple[int, list[KnowledgeShare]]:
    stmt = select(KnowledgeShare)
    for filter_cond in filters:
        stmt = stmt.where(filter_cond)
    total_result = await db.execute(select(func.count()).select_from(stmt.subquery()))
    total = total_result.scalar_one()
    result = await execute_list_page(
        db, stmt.offset((page - 1) * pagesize).limit(pagesize), KnowledgeShare,
        orderby=orderby, desc=desc,
    )
    return total, list(result.scalars().all())


async def get_source_kb_ids_by_target_kb_id_async(
    db: AsyncSession,
    filters: list,
) -> list:
    stmt = select(KnowledgeShare.source_kb_id, KnowledgeShare.source_workspace_id)
    for filter_cond in filters:
        stmt = stmt.where(filter_cond)
    result = await db.execute(stmt)
    return result.all()


async def create_knowledgeshare_async(
    db: AsyncSession,
    knowledgeshare: KnowledgeShareCreate,
    *,
    commit: bool = True,
) -> KnowledgeShare:
    """Create a relation; commit=False leaves the transaction to the caller."""
    try:
        db_share = KnowledgeShare(**knowledgeshare.model_dump())
        db.add(db_share)
        if not commit:
            await db.flush()
            return db_share
        await db.commit()
        await db.refresh(db_share)
        return db_share
    except Exception:
        await db.rollback()
        logger.exception(
            "Failed to create knowledge share: source_kb_id=%s",
            knowledgeshare.source_kb_id,
        )
        raise


async def get_shares_for_target_async(
    db: AsyncSession,
    source_kb_id: uuid.UUID,
    target_workspace_id: uuid.UUID,
) -> list[KnowledgeShare]:
    result = await db.execute(
        select(KnowledgeShare).where(
            KnowledgeShare.source_kb_id == source_kb_id,
            KnowledgeShare.target_workspace_id == target_workspace_id,
        )
    )
    return list(result.scalars().all())


async def get_knowledgeshare_by_id_async(
    db: AsyncSession,
    knowledgeshare_id: uuid.UUID,
) -> KnowledgeShare | None:
    result = await db.execute(
        select(KnowledgeShare).where(
            or_(
                KnowledgeShare.id == knowledgeshare_id,
                KnowledgeShare.target_kb_id == knowledgeshare_id,
            )
        )
    )
    return result.scalars().first()


async def get_knowledgeshare_by_id_in_source_workspace_async(
    db: AsyncSession,
    knowledgeshare_id: uuid.UUID,
    source_workspace_id: uuid.UUID,
) -> KnowledgeShare | None:
    result = await db.execute(
        select(KnowledgeShare).where(
            or_(
                KnowledgeShare.id == knowledgeshare_id,
                KnowledgeShare.target_kb_id == knowledgeshare_id,
            ),
            KnowledgeShare.source_workspace_id == source_workspace_id,
        )
    )
    return result.scalars().first()


async def get_knowledgeshare_by_target_kb_id_in_source_workspace_async(
    db: AsyncSession,
    target_kb_id: uuid.UUID,
    source_workspace_id: uuid.UUID,
) -> KnowledgeShare | None:
    result = await db.execute(
        select(KnowledgeShare).where(
            KnowledgeShare.target_kb_id == target_kb_id,
            KnowledgeShare.source_workspace_id == source_workspace_id,
        )
    )
    return result.scalars().first()


async def share_workspaces_available(
    db: AsyncSession, share: KnowledgeShare, tenant_id: uuid.UUID,
) -> bool:
    result = await db.execute(
        select(Workspace.tenant_id, Workspace.is_active)
        .where(Workspace.id.in_((share.source_workspace_id, share.target_workspace_id)))
    )
    workspaces = result.all()
    return len(workspaces) == 2 and all(
        workspace.is_active and workspace.tenant_id == tenant_id for workspace in workspaces
    )


async def update_reference_status(
    db: AsyncSession, share: KnowledgeShare, status: int,
) -> bool:
    # 与创建、撤销共享互斥，允许不同目标同时读取源库。
    source_type = await db.scalar(
        select(Knowledge.type).where(
            Knowledge.id == share.source_kb_id,
            Knowledge.workspace_id == share.source_workspace_id,
            Knowledge.status != 2,
            Knowledge.type != KnowledgeType.FOLDER,
            Knowledge.permission_id == PermissionType.Private,
        ).with_for_update(read=True)
    )
    if source_type is None:
        return False
    saved_id = await db.scalar(
        update(Knowledge)
        .where(
            Knowledge.id == share.target_kb_id,
            Knowledge.workspace_id == share.target_workspace_id,
            Knowledge.permission_id == PermissionType.Share,
            Knowledge.type == source_type,
            # 0 属于接收方自行停用，源方只能在共享中和已暂停之间切换。
            Knowledge.status.in_((1, 2)),
        )
        .values(status=status, updated_at=utcnow_naive())
        .returning(Knowledge.id)
    )
    return saved_id is not None


async def delete_knowledgeshare_by_id_async(
    db: AsyncSession,
    knowledgeshare_id: uuid.UUID,
) -> int:
    try:
        result = await db.execute(
            delete(KnowledgeShare).where(
                or_(
                    KnowledgeShare.id == knowledgeshare_id,
                    KnowledgeShare.target_kb_id == knowledgeshare_id,
                )
            )
        )
        await db.commit()
        return result.rowcount or 0
    except Exception:
        await db.rollback()
        logger.exception("Failed to delete knowledge share: share_id=%s", knowledgeshare_id)
        raise


async def delete_knowledgeshare_by_id_in_source_workspace_async(
    db: AsyncSession,
    knowledgeshare_id: uuid.UUID,
    source_workspace_id: uuid.UUID,
    *,
    commit: bool = True,
) -> int:
    try:
        result = await db.execute(
            delete(KnowledgeShare).where(
                or_(
                    KnowledgeShare.id == knowledgeshare_id,
                    KnowledgeShare.target_kb_id == knowledgeshare_id,
                ),
                KnowledgeShare.source_workspace_id == source_workspace_id,
            )
        )
        if commit:
            await db.commit()
        return result.rowcount or 0
    except Exception:
        await db.rollback()
        logger.exception(
            "Failed to delete knowledge share in workspace: share_id=%s workspace_id=%s",
            knowledgeshare_id,
            source_workspace_id,
        )
        raise
