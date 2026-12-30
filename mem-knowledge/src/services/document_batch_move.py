"""按原件移动选中文档，保护未选中的有效引用。"""

from collections import defaultdict
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ..errors import KnowledgeError
from ..models.owned import FILE_ROLE_SOURCE, Document, File
from ..repositories.document import DocumentBatchScope
from ..repositories.file import visible_file
from .document_batch import write_groups
from .folder_hierarchy import validate_file_move


def _move_originals(
    db: Session, kb_id: UUID, parent_id: UUID, file_ids: list[UUID],
) -> set[UUID]:
    def write(ids: list[UUID]) -> None:
        db.execute(
            update(File).where(File.kb_id == kb_id, File.id.in_(ids)).values(parent_id=parent_id)
        )

    return write_groups(db, file_ids, write)


async def move_documents(
    db: AsyncSession, scope: DocumentBatchScope, document_ids: list[UUID], parent_id: UUID,
) -> dict[UUID, str]:
    kb_id = scope.kb_id
    library = scope.library_query()
    if await db.scalar(library) is None:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
    # 目标目录是整批的前提，允许不同批次同时移入同一目录。
    if parent_id != kb_id and await db.scalar(
        select(File.id).where(
            File.kb_id == kb_id, File.id == parent_id, File.file_role == FILE_ROLE_SOURCE,
            File.file_ext == "folder", visible_file(),
        ).with_for_update(read=True)
    ) is None:
        raise KnowledgeError.from_code("KB_PARENT_FOLDER_NOT_FOUND")
    candidates = select(Document.file_id).where(
        Document.kb_id == kb_id, Document.id.in_(document_ids),
        Document.chunks_delete_requested_at.is_(None),
    )
    # 占用中的原件只影响关联的选中项，不阻塞其他原件。
    files = await db.execute(
        select(File.id, File.parent_id).where(
            File.kb_id == kb_id, File.file_role == FILE_ROLE_SOURCE,
            File.id.in_(candidates), File.file_ext != "folder",
        ).with_for_update(key_share=True, skip_locked=True)
    )
    parents = {row.id: row.parent_id if row.parent_id is not None else kb_id for row in files}
    await db.run_sync(validate_file_move, kb_id, parent_id)

    # 新增绑定也要锁原件。锁后重新读取有效引用，保护未选文档。
    references = await db.execute(
        select(Document.file_id, Document.id).where(
            Document.kb_id == kb_id, Document.file_id.in_(parents.keys()),
            Document.chunks_delete_requested_at.is_(None),
        )
    )
    by_file: dict[UUID, set[UUID]] = defaultdict(set)
    for file_id, document_id in references:
        by_file[file_id].add(document_id)

    selected = set(document_ids)
    unavailable = selected.copy()
    failures: dict[UUID, str] = {}
    movable: list[UUID] = []
    for file_id, linked in by_file.items():
        chosen = linked & selected
        if not chosen:
            continue
        unavailable.difference_update(chosen)
        if parents[file_id] == parent_id:
            continue
        if chosen != linked:
            failures.update(dict.fromkeys(chosen, "KB_DOCUMENT_SHARED_FILE"))
        else:
            movable.append(file_id)

    # 新增绑定先锁原件再锁库。移动不持有库行锁，等锁结束后重新检查库归属和状态。
    if await db.scalar(library) is None:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
    for file_id in await db.run_sync(_move_originals, kb_id, parent_id, movable):
        failures.update(dict.fromkeys(by_file[file_id], "KB_DOCUMENT_MOVE_FAILED"))
    failures.update(dict.fromkeys(unavailable, "KB_DOCUMENT_UNAVAILABLE"))
    return failures
