"""在已有业务结算提交后补一条本轮结论。没有轮询、补偿或业务回写。"""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from threading import BoundedSemaphore
from uuid import UUID

from sqlalchemy import and_, event, func, inspect, or_, select, tuple_
from sqlalchemy.orm import Session

from ..models.owned import Chunk, Document
from ..models.owned import DocumentProcessingRun as Run
from ..models.owned import DocumentProcessingStage as Stage
from ..models.owned import WikiDocumentState as Wiki
from ..models.owned import WikiFAQGenerationJob as Job
from ..models.owned import WikiPageVersion as Version
from .langfuse_metrics import TraceMetrics
from .observations import has_index_failure
from .query import elapsed, postprocess_stage, read_postprocess, sealed_index_failure
from .state import OPEN_STAGES
from .summary import file_type, span_id
from .telemetry import (
    STAGE_LABELS,
    VERDICTS,
    DocumentTelemetry,
    Interval,
    Link,
    Parent,
    _failure,
    finish,
)

_LABELS = {
    "succeeded": "成功",
    "failed": "失败",
    "partial_failed": "部分失败",
    "skipped": "已跳过",
    "disabled": "未启用",
    "not_run": "未执行",
    "cancelled": "已取消",
}
_CHILDREN = {"wiki": "Wiki", "faq": "FAQ", "graph": "知识图谱"}


@dataclass(frozen=True)
class _Timing:
    start: datetime | None
    end: datetime | None
    index_start: datetime | None = None
    index_end: datetime | None = None
    index_status: str | None = None


def _usage(stats: dict, prefix: str = "") -> dict:
    """只输出实测用量，汇总节点不写原生 usage_details，避免二次计费。"""
    result = {}
    for key, label in (("input", "输入Token"), ("output", "输出Token")):
        if prefix + key in stats:
            result[label] = stats[prefix + key]
    if result:
        result["总Token"] = sum(result.values())
    if prefix + "calls" in stats:
        result["模型调用次数"] = stats[prefix + "calls"]
    if prefix + "unmetered" in stats:
        result["未返回用量的调用数"] = stats[prefix + "unmetered"]
    return result


@dataclass
class _Changes:
    runs: set[UUID] = field(default_factory=set)
    sources: set[tuple[UUID, int]] = field(default_factory=set)
    batches: set[tuple[UUID, str]] = field(default_factory=set)
    snapshots: set[UUID] = field(default_factory=set)
    receipts: dict[UUID, int] = field(default_factory=dict)
    missing_post: tuple[UUID, int, str] | None = None

    def merge(self, child: _Changes):
        self.runs.update(child.runs)
        self.sources.update(child.sources)
        self.batches.update(child.batches)
        self.snapshots.update(child.snapshots)
        self.receipts.update(child.receipts)


def _transaction(db: Session):
    return db.get_nested_transaction() or db.get_transaction()


def _changes(db: Session) -> _Changes:
    return db.info.setdefault("trace_changes", {}).setdefault(_transaction(db), _Changes())


def _graph(db: Session, run_id: UUID):
    _changes(db).runs.add(run_id)


def _changed(db: Session, _context):
    # after_flush 只提取已加载的标识，不触发懒加载或新 SQL。
    try:
        for obj in db.dirty:
            if not isinstance(obj, (Run, Wiki, Job, Document)):
                continue
            state = inspect(obj)
            data = state.dict
            if isinstance(obj, Document):
                # 交接时关闭 Wiki 的来源停在 waiting_wiki，通过交接回执判断已跳过。
                previous = state.attrs.pending_handoffs.history.deleted
                if (
                    data.get("last_completed_batch_id")
                    and any(k.startswith("wiki") for keys in previous for k in (keys or []))
                    and not any(k.startswith("wiki") for k in data.get("pending_handoffs") or [])
                ):
                    _changes(db).batches.add((data["id"], data["last_completed_batch_id"]))
                continue
            column = "document_status" if isinstance(obj, Run) else "status"
            if not state.attrs[column].history.has_changes():
                continue
            status = data.get(column)
            if isinstance(obj, Run):
                if data.get("trace_id") and status in {"completed", "failed", "cancelled"}:
                    _changes(db).runs.add(data["run_id"])
            elif isinstance(obj, Wiki):
                if status in {"ready", "failed", "skipped", "cancelled"}:
                    _changes(db).sources.add((data["document_id"], data["requested_version"]))
            elif (
                status in {"succeeded", "failed", "cancelled"}
                and data.get("trigger_kind") == "first_publish"
            ):
                _changes(db).snapshots.add(data["source_snapshot_id"])
    except Exception as exc:
        _failure("收集结算标识", exc)


def _rollback(db: Session):
    db.info.get("trace_changes", {}).pop(_transaction(db), None)


def _index_receipts(db: Session, revisions: Mapping[UUID, int]):
    """仅查已确认失败的同批回执。没有执行端证据时不推断模型、耗时和请求标识。"""
    missing = Chunk.index_error.in_(
        (
            '{"model_message": "模型不存在"}',
            '{"model_message":"模型不存在"}',
        )
    )
    rows = db.execute(
        select(
            Run,
            func.count(),
            func.max(Chunk.index_attempts),
            func.count().filter(missing),
        )
        .join(Document, and_(Document.id == Run.document_id, Document.kb_id == Run.kb_id))
        .join(
            Chunk,
            and_(
                Chunk.knowledge_id == Run.kb_id,
                Chunk.document_id == Run.document_id,
                Chunk.batch_id == Run.source_batch_id,
                Chunk.index_status == "failed",
            ),
        )
        .where(
            tuple_(Run.run_id, Run.revision).in_(list(revisions.items())),
            sealed_index_failure(),
            Document.chunks_delete_requested_at.is_(None),
            Run.trace_id.is_not(None),
            Run.parent_span_id.is_not(None),
        )
        .group_by(Run.run_id)
    )
    for run, count, attempts, not_found in rows:
        fields = {
            "入库": "失败",
            "后处理": "未执行",
            "依据": "同批分块失败回执",
            "失败分块数": count,
        }
        if not_found:
            fields["模型不存在的分块数"] = not_found
        if not_found == count:
            fields["错误分类"] = "模型不存在"
        yield (
            run,
            ("failure", "indexing", attempts, "KB_INDEX_WRITE_FAILED", fields),
            _Timing(
                run.started_at,
                run.ingest_finished_at,
                index_status="failed",
            ),
        )


def _targets(db: Session, changes: _Changes):
    if changes.snapshots:
        for sources in db.scalars(
            select(Version.published_sources).where(
                Version.id.in_(changes.snapshots),
                Version.page_version == 1,
            )
        ):
            for row in sources or ():
                try:
                    changes.sources.add((UUID(str(row["document_id"])), int(row["version"])))
                except (ValueError, TypeError, KeyError):
                    continue
    filters = []
    if changes.runs:
        filters.append(Run.run_id.in_(changes.runs))
    if changes.batches:
        filters.append(tuple_(Run.document_id, Run.source_batch_id).in_(changes.batches))
    if changes.sources:
        filters.append(tuple_(Run.document_id, Run.wiki_version).in_(changes.sources))
    if not filters:
        return
    # 只保留本轮所属的当前批次。共享页面按发布来源扇出结论，不重复上报模型调用。
    rows = db.execute(
        select(Run, Stage)
        .join(Document, and_(Document.id == Run.document_id, Document.kb_id == Run.kb_id))
        .join(Stage, Stage.run_id == Run.run_id)
        .where(
            or_(*filters),
            Run.trace_id.is_not(None),
            Run.parent_span_id.is_not(None),
            Run.status_detail.is_distinct_from("superseded"),
            Run.document_status.in_(("completed", "failed", "cancelled")),
            Document.chunks_delete_requested_at.is_(None),
            or_(
                Run.document_status != "completed",
                and_(
                    Document.last_completed_batch_id == Run.source_batch_id,
                    Document.active_batch_id.is_(None),
                ),
            ),
        )
    )
    groups = defaultdict(dict)
    stages = defaultdict(dict)
    for run, stage in rows:
        groups[run.kb_id, run.workspace_id, run.tenant_id][run.document_id] = run
        stages[run.run_id][stage.stage_code] = stage
    for runs in groups.values():
        scope = next(iter(runs.values()))
        linked = {
            did: r
            for did, r in runs.items()
            if r.wiki_version is not None
            and r.document_status == "completed"
            and stages[r.run_id]["postprocess"].status in OPEN_STAGES
        }
        diagnostics = defaultdict(list)
        related = read_postprocess(db, scope, scope.kb_id, linked, diagnostics=diagnostics)
        for run in runs.values():
            source = related.get(run.document_id)
            if run.document_id in linked and source is None:
                continue
            yield run, stages[run.run_id], source, diagnostics[run.document_id]


def _verdict(run, stages, source, diagnostics, post):
    if run.document_status != "completed":
        stage = stages.get(run.current_stage)
        cancelled = run.document_status == "cancelled"
        kind = "cancelled" if cancelled else "failure"
        if cancelled and run.error_code == "superseded":
            kind = "superseded"
        return (
            kind,
            run.current_stage,
            stage.attempt_count if stage else run.attempt,
            run.error_code,
            {
                "入库": VERDICTS[kind] if cancelled else "失败",
                "后处理": "未执行",
            },
        )
    if post.status not in _LABELS:
        return None
    fields = {"入库": "成功", "后处理": _LABELS[post.status]}
    for child in post.children:
        fields[_CHILDREN[child.code]] = _LABELS.get(child.status, "未记录")
    failed = [c for c in post.children if c.status in {"failed", "partial_failed"}]
    if not failed:
        return ("cancelled" if post.status == "cancelled" else "success", None, None, None, fields)
    primary = next((c for c in failed if c.status == "failed"), failed[0])
    code = primary.error_code
    attempts = primary.attempt_count
    if source and primary.code == "wiki":
        code = source[0].error_code or next(
            (d.page_error for d in diagnostics if d.page_error), code
        )
        attempts = max([attempts, *(d.page_attempts or 0 for d in diagnostics)])
    elif source and primary.code == "faq":
        code = next((d.job_error for d in diagnostics if d.job_error), code)
    return (
        "partial_failure" if post.status == "partial_failed" else "post_failure",
        primary.code,
        attempts or None,
        code,
        fields,
    )


class OutcomeReporter:
    """单进程有界异步读取，事务回调只交接主键。关闭或上报失败均不改变业务结果。"""

    def __init__(self, database, telemetry: DocumentTelemetry):
        self.database = database
        self.telemetry = telemetry
        telemetry.on_missing_post_result = self._missing_post
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kb-trace")
        self.capacity = BoundedSemaphore(256)
        # 高频用量事件不能占用终态结算的全部名额。
        self.measure_capacity = BoundedSemaphore(128)
        self.metrics = None
        try:
            self.metrics = TraceMetrics(telemetry.settings)
            telemetry.on_measure = self._measure
        except Exception as exc:
            _failure("初始化跨进程统计", exc)
        # 多页在同一进程接连完成时，多个提交回调可能读到同一份结论。
        self._recent = OrderedDict()

    def _measure(self, trace_id: str, kind: str, values: dict) -> Future | None:
        # 与结果共用单线程 FIFO。用量在提交业务回执之前入队，不在业务线程中等待网络。
        if not self.measure_capacity.acquire(blocking=False):
            _failure("统计队列已满", BufferError())
            return None

        def record():
            try:
                return self.metrics.record(trace_id, kind, values)
            except Exception as exc:
                _failure("保存轮次统计", exc)
                return None
            finally:
                self.measure_capacity.release()

        try:
            return self.pool.submit(record)
        except Exception:
            self.measure_capacity.release()
            raise

    def watch(self, db: Session):
        try:
            db.info["trace_graph_result"] = _graph
            db.info["trace_index_receipts"] = self._receipts
            event.listen(db, "after_flush", _changed)
            event.listen(db, "after_commit", self._committed)
            event.listen(db, "after_rollback", _rollback)
        except Exception as exc:
            _failure("绑定结算事件", exc)

    def _committed(self, db: Session):
        try:
            tx = _transaction(db)
            pending = db.info.get("trace_changes", {})
            changes = pending.pop(tx, None)
            if not changes:
                return
            if tx.nested:
                pending.setdefault(tx.parent, _Changes()).merge(changes)
                return
            self._submit(changes)
        except Exception as exc:
            _failure("提取结算摘要", exc)

    def _receipts(self, revisions: dict[UUID, int]):
        if revisions:
            self._submit(_Changes(receipts=revisions))

    def _missing_post(self, run_id: UUID, revision: int, trace_id: str):
        self._submit(_Changes(runs={run_id}, missing_post=(run_id, revision, trace_id)))

    def _submit(self, changes: _Changes):
        try:
            if not self.capacity.acquire(blocking=False):
                _failure("结算队列已满", BufferError())
                return
            try:
                self.pool.submit(self._report, changes)
            except Exception:
                self.capacity.release()
                raise
        except Exception as exc:
            _failure("提交结算摘要", exc)

    def _results(self, db: Session, changes: _Changes):
        if changes.receipts:
            pending = {
                key: version
                for key, version in changes.receipts.items()
                if key not in self._recent or self._recent[key][0] != version
            }
            if pending:
                yield from _index_receipts(db, pending)
        for run, stages, source, diagnostics in _targets(db, changes):
            post = None
            if run.document_status == "completed":
                post = postprocess_stage(
                    stages["postprocess"],
                    source,
                    stages.get("graph"),
                    wiki_enabled=run.wiki_version is not None,
                )
            verdict = _verdict(run, stages, source, diagnostics, post)
            if changes.missing_post:
                if changes.missing_post != (run.run_id, run.revision, run.trace_id):
                    continue
                if not verdict or verdict[0] not in {"post_failure", "partial_failure"}:
                    continue
                verdict[-1]["依据"] = "本轮后处理回执"
            end = run.ingest_finished_at
            if post and post.ended_at:
                end = datetime.fromisoformat(post.ended_at).replace(tzinfo=None)
            index = stages.get("indexing")
            yield (
                run,
                verdict,
                _Timing(
                    run.started_at,
                    end,
                    index.started_at if index else None,
                    index.ended_at if index else None,
                    index.status if index else None,
                ),
            )

    def _index_summary(self, link: Link, timing: _Timing, stats: dict) -> None:
        if not timing.index_start and not stats.get("batches"):
            return
        trace_id = link.parent.trace_id
        group = self.telemetry.begin(
            "document.index.group",
            parent=link.parent,
            link=link,
            stage="indexing",
            interval=Interval(
                "向量化与索引", span_id(trace_id, "index"), timing.index_start, timing.index_end
            ),
        )
        if group:
            if group.summary.mode != "off":
                group.summary.outputs.update(_usage(stats, "index_"))
                if stats.get("batches"):
                    group.summary.outputs["执行批次"] = stats["batches"]
                    group.summary.outputs["累计处理条数"] = stats["items"]
            result = {"failed": "failure", "cancelled": "aborted"}.get(timing.index_status)
            finish(group, result=result)

    def _publish(self, link: Link, seq: int, revision: int, verdict, timing: _Timing):
        kind, stage, attempts, code, fields = verdict
        # 失败分块数可能随回执陆续到齐而改变，不把同一失败再次计为一次结论。
        signature = f"{kind}:{stage}:{code}"
        recent = self._recent.get(link.run_id)
        if recent and recent[1] == signature:
            self._recent[link.run_id] = (revision, signature)
            return
        trace_id = link.parent.trace_id
        modern = link.parent.span_id == span_id(trace_id, "run")
        claim = None
        stats = {}
        if self.metrics:
            try:
                claim = self.metrics.claim(link.run_id, signature)
            except Exception as exc:
                _failure("跨进程结算去重", exc)
        if claim == 0:
            self._remember(link.run_id, revision, signature)
            return
        if not modern and fields.get("依据") == "同批分块失败回执":
            try:
                if has_index_failure(self.telemetry.settings, trace_id, link.run_id):
                    self._remember(link.run_id, revision, signature)
                    return
            except Exception as exc:
                _failure("核对既有索引结论", exc)
        first = claim == 2 if claim is not None else recent is None
        # 新轮次接管会关闭旧轮次。旧轮次已有失败回执时，不再追加相互矛盾的取消结论。
        if kind == "superseded" and not first:
            self._remember(link.run_id, revision, signature)
            return
        interval = None
        if first and modern:
            if self.metrics:
                try:
                    stats = self.metrics.read(trace_id)
                except Exception as exc:
                    _failure("读取轮次统计", exc)
            operation = {
                "上传": "文档上传",
                "重新解析": "文档重新解析",
                "切换向量模型": "切换向量模型",
            }.get(stats.get("operation"), "文档处理")
            interval = Interval(
                f"{operation} · {VERDICTS[kind]}",
                link.parent.span_id,
                timing.start,
                timing.end,
                root=True,
            )
        span = self.telemetry.begin(
            "document.outcome",
            parent=link.parent,
            link=link,
            verdict=kind,
            inputs={"轮次": seq},
            stage=stage,
            attempt=attempts,
            interval=interval,
        )
        if not span:
            if claim:
                self.metrics.release(link.run_id, signature, first)
            return
        if span.summary.mode != "off":
            span.summary.outputs.update(fields)
            span.summary.outputs["本轮结果"] = VERDICTS[kind]
            label = STAGE_LABELS.get(stage) or _CHILDREN.get(stage)
            if label and kind not in {"cancelled", "superseded"}:
                span.summary.outputs["失败环节"] = label
                span.metadata["stage"] = label
            if interval:
                if stats.get("operation") in ("上传", "重新解析", "切换向量模型"):
                    span.summary.inputs["操作"] = stats["operation"]
                if stats.get("file_type"):
                    span.summary.inputs["文件类型"] = file_type("." + stats["file_type"])
                span.summary.outputs.update(_usage(stats))
                duration = elapsed(timing.start, timing.end, on_timeline=True)
                if duration is not None:
                    span.summary.outputs["总耗时毫秒"] = duration
                    span.metadata["total_duration_ms"] = duration
                else:
                    span.summary.outputs["总耗时"] = "未记录"
                    span.summary.outputs["计时说明"] = "缺少完整起止时间，仅记录结论"
                if stats.get("batches"):
                    span.summary.outputs["索引批次数"] = stats["batches"]
        result = {"post_failure": "failure", "cancelled": "aborted"}.get(kind, kind)
        if not finish(span, result=result, code=code):
            if claim:
                self.metrics.release(link.run_id, signature, first)
            return
        self._remember(link.run_id, revision, signature)
        if interval:
            self._index_summary(link, timing, stats)

    def _remember(self, run_id, revision, signature):
        self._recent[run_id] = (revision, signature)
        if len(self._recent) > 1024:
            self._recent.popitem(last=False)

    def _report(self, changes: _Changes):
        try:
            results = []
            with self.database.sync_session() as db:
                for run, verdict, timing in self._results(db, changes):
                    if verdict:
                        link = Link(
                            self.telemetry,
                            Parent(run.trace_id, run.parent_span_id),
                            run_id=run.run_id,
                            task_id=run.source_batch_id.partition(":")[2],
                        )
                        results.append((link, run.run_seq, run.revision, verdict, timing))
            for args in results:
                try:
                    self._publish(*args)
                except Exception as exc:
                    _failure("上报处理结果", exc)
        except Exception as exc:
            _failure("读取处理结果", exc)
        finally:
            self.capacity.release()

    def close(self):
        self.telemetry.on_missing_post_result = None
        self.telemetry.on_measure = None
        self.pool.shutdown(wait=True)
        if self.metrics:
            try:
                self.metrics.close()
            except Exception as exc:
                _failure("关闭轮次统计", exc)
