"""问答条目以数据集为读取边界。外部调用前释放事务，不对库或条目加显式行锁。"""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.dependencies import Principal
from ..api.schemas.qa_entries import QARecord, normalized
from ..errors import KnowledgeError
from ..models.owned import Knowledge, KnowledgeShare, PermissionType, QAEntry, QAJob, QASettings
from ..models.references import Workspace
from ..utils.datetime_utils import to_timestamp_ms, utcnow_naive


def missing():
    return KnowledgeError.from_code("KB_RESOURCE_NOT_FOUND", status_code=404)


def conflict(reason: str):
    return KnowledgeError.from_code("KB_STATE_CONFLICT", diagnostic=reason)


@dataclass(frozen=True)
class Library:
    kb_id: UUID
    tenant_id: UUID
    workspace_id: UUID
    dataset_id: UUID
    generation: UUID
    version: int
    embedding_id: UUID
    index_mode: str
    question_index_mode: str

    @property
    def config(self):
        return {"index_mode": self.index_mode, "question_index_mode": self.question_index_mode}

    @property
    def index_name(self):
        return f"qa_{self.kb_id.hex}_{self.generation.hex}"

    @property
    def active(self):
        return and_(
            QAEntry.kb_id == self.kb_id,
            QAEntry.dataset_id == self.dataset_id,
            QAEntry.deleted_at.is_(None),
        )


async def library(db: AsyncSession, kb_id: UUID, principal: Principal, *, write=False) -> Library:
    """共享引用只允许读，按来源空间的真实库查条目。"""
    owner = (
        await db.execute(
            select(Knowledge.permission_id, Knowledge.status)
            .join(Workspace, Workspace.id == Knowledge.workspace_id)
            .where(
                Knowledge.id == kb_id,
                Knowledge.type == "QA",
                Knowledge.status != 2,
                Knowledge.workspace_id == principal.workspace_id,
                Workspace.tenant_id == principal.tenant_id,
                Workspace.is_active.is_(True),
            )
        )
    ).one_or_none()
    if owner is None:
        raise missing()
    source_workspace = principal.workspace_id
    if owner.permission_id == PermissionType.Share:
        if write:
            raise KnowledgeError.from_code("KB_HTTP_FORBIDDEN")
        source = (
            await db.execute(
                select(KnowledgeShare.source_kb_id, KnowledgeShare.source_workspace_id).where(
                    KnowledgeShare.target_workspace_id == source_workspace,
                    KnowledgeShare.target_kb_id == kb_id,
                )
            )
        ).one_or_none()
        if source is None or owner.status != 1:
            raise missing()
        kb_id, source_workspace = source
    result = await load_library(db, kb_id)
    if (
        result is None
        or result.tenant_id != principal.tenant_id
        or result.workspace_id != source_workspace
    ):
        raise missing()
    return result


async def load_library(db, kb_id, *, active_only=False):
    row = (
        await db.execute(
            select(
                QASettings.kb_id,
                QASettings.tenant_id,
                QASettings.workspace_id,
                QASettings.dataset_id,
                QASettings.generation,
                QASettings.version,
                Knowledge.embedding_id,
                QASettings.index_mode,
                QASettings.question_index_mode,
            )
            .join(Knowledge, Knowledge.id == QASettings.kb_id)
            .join(Workspace, Workspace.id == QASettings.workspace_id)
            .where(
                QASettings.kb_id == kb_id,
                Workspace.tenant_id == QASettings.tenant_id,
                Workspace.is_active.is_(True),
                Knowledge.workspace_id == QASettings.workspace_id,
                Knowledge.permission_id == PermissionType.Private,
                Knowledge.type == "QA",
                Knowledge.status == 1 if active_only else Knowledge.status != 2,
            )
        )
    ).one_or_none()
    return Library(*row) if row else None


def active_operation(kb_id):
    return select(QAJob).where(
        QAJob.kb_id == kb_id,
        QAJob.kind.in_(("import", "rebuild")),
        QAJob.status.in_(("pending", "running")),
    )


def check_idle(kind):
    if kind:
        raise conflict(
            "正在切换嵌入模型，请稍后重试" if kind == "rebuild" else "正在导入问答，请稍后重试"
        )


async def require_idle(db, kb_id):
    """尽早返回具体提示。竞态由 qa_jobs 的活动任务唯一索引裁决。"""
    check_idle(await db.scalar(active_operation(kb_id).with_only_columns(QAJob.kind)))


async def summaries(db, ids):
    if not ids:
        return {}
    counts = (
        select(
            QAEntry.kb_id,
            QAEntry.dataset_id,
            func.count().label("total"),
            func.count().filter(QAEntry.is_enabled).label("enabled"),
        )
        .join(
            QASettings,
            and_(QASettings.kb_id == QAEntry.kb_id, QASettings.dataset_id == QAEntry.dataset_id),
        )
        .where(QAEntry.kb_id.in_(ids), QAEntry.deleted_at.is_(None))
        .group_by(QAEntry.kb_id, QAEntry.dataset_id)
        .subquery()
    )
    result = {}
    for settings, total, enabled, job in await db.execute(
        select(QASettings, counts.c.total, counts.c.enabled, QAJob)
        .outerjoin(
            counts,
            and_(counts.c.kb_id == QASettings.kb_id, counts.c.dataset_id == QASettings.dataset_id),
        )
        .outerjoin(QAJob, QAJob.id == QASettings.rebuild_id)
        .where(QASettings.kb_id.in_(ids))
    ):
        result[settings.kb_id] = {
            "qa_count": total or 0,
            "qa_enabled_count": enabled or 0,
            "qa_config": settings.config,
            "qa_rebuild": None
            if job is None
            else {
                "task_id": job.id,
                "status": job.status,
                "target_config": job.args["config"],
                "target_embedding_id": job.args["embedding_id"],
                "error_message": job.progress.get("error"),
            },
        }
    return result


def stage(db, kb_id, actor_id, kind, args, *, delay=0):
    job = QAJob(
        id=uuid4(),
        kb_id=kb_id,
        kind=kind,
        actor_id=actor_id,
        args=args,
        next_at=utcnow_naive() + timedelta(seconds=delay),
    )
    db.add(job)
    return job


async def advance(db, lib, *, expected_version=False, **values):
    """只串行化提交点。独立条目写入无需库版本相同；切换数据集必须比较版本。"""
    conditions = [
        QASettings.kb_id == lib.kb_id,
        QASettings.dataset_id == lib.dataset_id,
        QASettings.generation == lib.generation,
        select(Knowledge.id)
        .where(
            Knowledge.id == lib.kb_id,
            Knowledge.status != 2,
            Knowledge.embedding_id == lib.embedding_id,
        )
        .exists(),
    ]
    if expected_version:
        conditions.append(QASettings.version == lib.version)
    version = await db.scalar(
        update(QASettings)
        .where(*conditions)
        .values(version=QASettings.version + 1, **values)
        .returning(QASettings.version)
        .execution_options(synchronize_session=False)
    )
    if version is None:
        raise conflict("知识库或索引配置已变化，请刷新")
    return version


def readable_entries(lib, keyword, is_enabled):
    stmt = select(QAEntry).where(lib.active)
    if is_enabled is not None:
        stmt = stmt.where(QAEntry.is_enabled == is_enabled)
    if keyword and (term := keyword.strip()):
        if "\x00" in term:
            raise KnowledgeError.from_code(
                "KB_VALIDATION_ERROR", status_code=422, diagnostic="keyword 含无效字符"
            )

        def contains_item(column):
            values = func.jsonb_array_elements_text(column).table_valued("value")
            return (
                select(1)
                .select_from(values)
                .where(values.c.value.icontains(term, autoescape=True))
                .exists()
            )

        stmt = stmt.where(
            or_(
                QAEntry.standard_question.icontains(term, autoescape=True),
                QAEntry.standard_answer.icontains(term, autoescape=True),
                QAEntry.source.icontains(term, autoescape=True),
                contains_item(QAEntry.similar_questions),
                contains_item(QAEntry.negative_questions),
            )
        )
    return stmt.order_by(QAEntry.updated_at.desc(), QAEntry.id.desc())


async def get_entry(db, lib, entry_id):
    entry = await db.scalar(select(QAEntry).where(lib.active, QAEntry.id == entry_id))
    if entry is None:
        raise missing()
    return entry


def serialize(row, kb_id):
    return {
        "id": row.id,
        "kb_id": kb_id,
        **{k: getattr(row, k) for k in QARecord.model_fields},
        "source": row.source,
        "created_at": to_timestamp_ms(row.created_at),
        "updated_at": to_timestamp_ms(row.updated_at),
        "indexing": {
            "status": row.index_status,
            "retryable": row.index_status == "failed",
            "error_message": row.index_error,
        },
    }


def new_entry(lib, actor_id, content, *, source="手动创建", entry_id=None):
    return QAEntry(
        id=entry_id or uuid4(),
        kb_id=lib.kb_id,
        dataset_id=lib.dataset_id,
        question_key=normalized(content.standard_question),
        **content.model_dump(),
        source=source,
        created_by=actor_id,
        updated_by=actor_id,
        row_version=1,
        content_revision=1,
        index_status="ready" if content.is_enabled else "disabled",
    )
