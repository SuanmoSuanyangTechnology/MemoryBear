"""仅在业务事务之外按现有批次、任务和首发快照关联调用，不改任务归属。"""

from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select, tuple_, update

from ..models.owned import DocumentProcessingRun as Run
from ..models.owned import WikiDocumentState as Wiki
from ..models.owned import WikiPageVersion
from .telemetry import Link, Parent, _failure, embedding_callback, observe

if TYPE_CHECKING:
    from ..application.runtime import ProcessRuntime


def _link(runtime, run, stage, attempt=None):
    if run and run.trace_id and run.parent_span_id:
        return Link(
            runtime.document_telemetry, Parent(run.trace_id, run.parent_span_id), stage, attempt
        )
    return None


@dataclass
class IndexRun:
    runtime: "ProcessRuntime"
    run_id: UUID
    parent: Link | None
    revision: int
    detail: str | None

    def embedding(self, started: bool) -> bool:
        """按轮次条件推进。首次转入 ES 写入后，不因后续分块来回切换主文案。"""
        if started and self.detail not in {None, "retry_wait"}:
            return False
        detail = "embedding" if started else "indexing"
        try:
            with self.runtime.database.sync_session() as db, db.begin():
                version = db.scalar(
                    update(Run)
                    .where(
                        Run.run_id == self.run_id,
                        Run.revision == self.revision,
                        Run.document_status == "finalizing",
                    )
                    .values(status_detail=detail, revision=Run.revision + 1)
                    .returning(Run.revision)
                )
            if version is not None:
                self.revision, self.detail = version, detail
                return True
        except Exception as exc:
            _failure("更新索引阶段", exc)
        return False


def index_links(runtime, claims):
    pairs = {(c.document_id, c.batch_id) for c in claims if c.batch_id and not c.deleted}
    if not pairs:
        return {}
    try:
        with runtime.database.sync_session() as db:
            rows = db.scalars(
                select(Run).where(
                    tuple_(Run.document_id, Run.source_batch_id).in_(pairs),
                    Run.document_status.in_(("processing", "finalizing")),
                )
            )
            return {
                (r.document_id, r.source_batch_id): IndexRun(
                    runtime,
                    r.run_id,
                    _link(runtime, r, "indexing"),
                    r.revision,
                    r.status_detail,
                )
                for r in rows
            }
    except Exception as exc:
        _failure("关联索引", exc)
        return {}


@contextmanager
def index_observation(links, claims):
    # 现有索引器按文档成组。排除手动编辑、历史清理和无法安全归属的混合项。
    keys = {(c.document_id, c.batch_id) for c in claims if not c.deleted}
    source = links.get(next(iter(keys))) if len(keys) == 1 else None
    link = source.parent if source else None
    if link:
        link = Link(link.service, link.parent, link.stage, max(c.attempts for c in claims))
    with (
        embedding_callback(source.embedding if source else None),
        observe(link, "document.index", count=len(claims)),
    ):
        yield


def _wiki_parent(runtime, snapshot, stage):
    if not snapshot or not runtime.document_telemetry.enabled:
        return None
    try:
        kb_id = UUID(str(snapshot["kb_id"]))
        with runtime.database.sync_session() as db:
            if stage == "faq":
                sources = (
                    db.scalar(
                        select(WikiPageVersion.published_sources).where(
                            WikiPageVersion.id == UUID(str(snapshot["source_snapshot_id"])),
                            WikiPageVersion.kb_id == kb_id,
                            WikiPageVersion.page_version == 1,
                        )
                    )
                    or []
                )
            elif stage == "wiki.reduce":
                sources = snapshot.get("participants", [])
            else:
                sources = [snapshot]
            pairs = {
                (
                    UUID(str(item["document_id"])),
                    int(item.get("requested_version") or item["version"]),
                )
                for item in sources
            }
            if not pairs:
                return None
            # 多文档共享时只向一个参与轮次记实际调用，其他轮次使用已发布来源的摘要。
            rows = db.execute(
                select(Run, Wiki.source_task_id)
                .join_from(Run, Wiki, Wiki.document_id == Run.document_id)
                .where(
                    Run.kb_id == kb_id,
                    Run.document_status == "completed",
                    Run.trace_id.is_not(None),
                    Run.wiki_version == Wiki.requested_version,
                    tuple_(Wiki.document_id, Wiki.requested_version).in_(pairs),
                )
                .order_by(Run.document_id, Run.run_seq.desc())
            )
            for run, task_id in rows:
                if run.source_batch_id.partition(":")[2] == task_id:
                    return _link(runtime, run, "faq" if stage == "faq" else "wiki")
    except Exception as exc:
        _failure("关联后处理", exc)
    return None


def wiki_observation(runtime, snapshot, stage):
    return observe(_wiki_parent(runtime, snapshot, stage), "wiki.faq" if stage == "faq" else stage)
