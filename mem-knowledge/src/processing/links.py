"""仅在业务事务之外按现有批次、任务和首发快照关联调用，不改任务归属。"""

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select, tuple_, update

from ..models.owned import DocumentProcessingRun as Run
from ..models.owned import WikiDocumentState as Wiki
from ..models.owned import WikiFAQGenerationJob, WikiPageVersion
from ..models.owned.wiki import WikiReduceDelivery
from .summary import span_id
from .telemetry import Link, Parent, _failure, embedding_callback, observe

if TYPE_CHECKING:
    from ..application.runtime import ProcessRuntime


def _link(runtime, run, stage, attempt=None, *, shared=False):
    if run and run.trace_id and run.parent_span_id:
        return Link(
            runtime.document_telemetry,
            Parent(run.trace_id, run.parent_span_id),
            stage,
            attempt,
            run.run_id,
            run.kb_id if stage == "indexing" else None,
            run.source_batch_id.partition(":")[2],
            shared,
        )
    return None


def qa_preparation(runtime, document_id, batch):
    """问答源配置在接管前读取，仅关联本批已登记且上下文一致的追踪。"""
    from .state import Attempt
    from .telemetry import source_link

    link = None
    try:
        if runtime.document_telemetry.enabled:
            with runtime.database.sync_session() as db:
                run = db.scalar(
                    select(Run).where(
                        Run.document_id == document_id,
                        Run.source_batch_id == batch,
                        Run.document_status.in_(("pending", "failed")),
                    )
                )
                if run and run.trace_id:
                    link = source_link(
                        runtime,
                        Attempt(
                            run.run_id,
                            run.attempt + 1,
                            run.trace_id,
                            run.parent_span_id,
                            run.kb_id,
                            batch.partition(":")[2],
                        ),
                    )
    except Exception as exc:
        _failure("关联问答配置", exc)
    return observe(link, "stage.load_document", stage="load_document")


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


_receipts: ContextVar[Counter | None] = ContextVar("document_index_receipts", default=None)


def record_index_receipts(statuses):
    """事务提交后只统计当前索引组的已确认回执，过期领取不会计为写入成功。"""
    receipts = _receipts.get()
    if receipts is not None:
        receipts.update(statuses)


@contextmanager
def index_observation(links, claims):
    # 现有索引器按文档成组。排除手动编辑、历史清理和无法安全归属的混合项。
    keys = {(c.document_id, c.batch_id) for c in claims if not c.deleted}
    source = links.get(next(iter(keys))) if len(keys) == 1 else None
    link = source.parent if source else None
    if link:
        trace_id = link.parent.trace_id
        if link.parent.span_id == span_id(trace_id, "run"):
            link = replace(link, parent=Parent(trace_id, span_id(trace_id, "index")))
        link = replace(link, attempt=max(c.attempts for c in claims))
    with (
        embedding_callback(source.embedding if source else None),
        observe(link, "document.index", count=len(claims)) as node,
    ):
        if node is None:
            yield
            return
        receipts = Counter()
        token = _receipts.set(receipts)
        try:
            yield
        finally:
            _receipts.reset(token)
        failed, retry, done = receipts["failed"], receipts["pending"], receipts["done"]
        skipped = max(0, len(claims) - done - failed - retry)
        if failed:
            result = "partial_failure" if done else "failure"
        elif retry:
            result = "retry"
        else:
            result = "skipped" if skipped else "success"
        node.record(
            result=result,
            code="KB_INDEX_WRITE_FAILED" if failed or retry else None,
            outputs={"确认数": done, "失败数": failed, "重试数": retry, "跳过数": skipped},
        )


def _wiki_parent(runtime, snapshot, stage, participants=None):
    if not snapshot or not runtime.document_telemetry.enabled:
        return None
    try:
        kb_id = UUID(str(snapshot["kb_id"]))
        with runtime.database.sync_session() as db:
            attempt = None
            if participants:
                sources = participants
            elif stage == "faq":
                job = WikiFAQGenerationJob
                attempt = db.scalar(
                    select(job.failure_attempt + 1).where(
                        job.kb_id == kb_id,
                        job.id == UUID(str(snapshot["job_id"])),
                    )
                )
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
                if snapshot.get("page_id"):
                    page = WikiReduceDelivery
                    attempt = db.scalar(
                        select(page.attempts).where(
                            page.kb_id == kb_id,
                            page.page_id == UUID(str(snapshot["page_id"])),
                        )
                    )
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
                select(Run, Wiki.source_task_id, Wiki.failure_attempt)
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
            for run, task_id, failures in rows:
                if run.source_batch_id.partition(":")[2] != task_id:
                    continue
                from celery import current_task

                request = getattr(current_task, "request", None)
                if stage == "wiki.map" and not participants:
                    attempt = failures + 1
                if not attempt and getattr(request, "retries", None) is not None:
                    attempt = request.retries + 1
                link = _link(
                    runtime,
                    run,
                    "faq" if stage == "faq" else "wiki",
                    attempt,
                    shared=len(pairs) > 1 or len(snapshot.get("sources", ())) > 1,
                )
                if link:
                    return replace(link, task_id=getattr(request, "id", None)), len(pairs)
    except Exception as exc:
        _failure("关联后处理", exc)
    return None


def wiki_observation(runtime, snapshot, stage, *, participants=None):
    parent = _wiki_parent(runtime, snapshot, stage, participants)
    link, count = parent or (None, None)
    inputs = {"参与来源数": count, "共享调用": bool(link and link.shared)}
    if participants:
        inputs["批量规划"] = True
    elif snapshot:
        if stage == "faq":
            inputs["来源版本"] = 1
        elif stage == "wiki.map":
            inputs["来源版本"] = snapshot.get("requested_version")
        else:
            inputs["参与来源数"] = len(snapshot.get("sources", ()))
    return observe(link, "wiki.faq" if stage == "faq" else stage, inputs=inputs)
