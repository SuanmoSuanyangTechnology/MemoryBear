"""文档处理的两层状态投影。仅记录现有批次已接受的业务事件，不调度工作。"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import case, select, update
from sqlalchemy.orm import Session

from ..models.owned import Document, Knowledge
from ..models.owned import DocumentProcessingRun as Run
from ..models.owned import DocumentProcessingStage as Stage
from ..models.references import Workspace
from ..utils.datetime_utils import utcnow_naive

MAIN_STAGES = ("parse", "chunking", "multimodal", "indexing", "postprocess")
CHILD_STAGES = ("wiki", "faq")
IN_FLIGHT = ("pending", "processing", "finalizing")
OPEN_STAGES = ("pending", "running", "retry_wait")

# 只允许原批次生命周期确认的转换。失败后同批再次进入由 start_batch 判断。
DOCUMENT_TRANSITIONS = {
    "pending": {"processing", "failed", "cancelled", "deleting"},
    "processing": {"finalizing", "failed", "cancelled", "deleting"},
    "finalizing": {"completed", "failed", "cancelled", "deleting"},
    "failed": {"processing", "finalizing", "deleting"},
    "completed": {"deleting"},
    "cancelled": {"deleting"},
}
TASK_TRANSITIONS = {
    "pending": {"dispatch_unknown", "active", "failed", "cancelled"},
    "dispatch_unknown": {"pending", "active", "failed", "cancelled"},
    "active": {"completed", "retry_wait", "failed", "cancelled"},
    "retry_wait": {"active", "cancelled"},
}


@dataclass(frozen=True)
class Attempt:
    run_id: uuid.UUID
    number: int
    trace_id: str | None
    parent_span_id: str | None


def _move(run: Run, status: str) -> None:
    if status != run.document_status:
        if status not in DOCUMENT_TRANSITIONS.get(run.document_status, ()):
            raise ValueError(f"非法文档状态转换 {run.document_status} -> {status}")
        run.document_status = status


def _task(run: Run, status: str) -> None:
    if status in TASK_TRANSITIONS.get(run.task_status, ()):
        run.task_status = status


def _start(stage: Stage, now: datetime) -> None:
    if stage.status != "running":
        stage.attempt_count += 1
    stage.started_at = stage.started_at or now
    stage.ended_at = None
    stage.error_code = None
    stage.status = "running"


def _end(stage: Stage, now: datetime, status: str, code: str | None = None) -> None:
    stage.status = status
    stage.ended_at = now if stage.started_at else None
    stage.error_code = code


def _all(db: Session, run: Run) -> dict[str, Stage]:
    return {s.stage_code: s for s in db.scalars(select(Stage).where(Stage.run_id == run.run_id))}


def has_run(db: Session, document_id: uuid.UUID) -> bool:
    return db.scalar(select(Run.run_id).where(Run.document_id == document_id).limit(1)) is not None


def _find(db: Session, doc: Document, batch: str | None) -> Run | None:
    if not batch:
        return None
    return db.scalar(
        select(Run).where(
            Run.document_id == doc.id,
            Run.kb_id == doc.kb_id,
            Run.source_batch_id == batch,
        )
    )


def _save(db: Session, run: Run) -> None:
    # 与原文档写入共用事务。并发阶段事件只增加版本，不用旧快照覆盖版本。
    run.revision = Run.revision + 1
    db.flush()


def register(db: Session, doc: Document, batch: str, *, trace: tuple[str, str] | None) -> None:
    """调用方已按原规则锁定单个文档，不增加知识库锁。"""
    previous = db.scalar(
        select(Run).where(Run.document_id == doc.id).order_by(Run.run_seq.desc()).limit(1)
    )
    if previous and previous.source_batch_id == batch:
        return
    if previous and previous.document_status in IN_FLIGHT:
        _stop(db, previous, "cancelled", "superseded")
    tenant_id, workspace_id = db.execute(
        select(Workspace.tenant_id, Knowledge.workspace_id)
        .join_from(Knowledge, Workspace, Knowledge.workspace_id == Workspace.id)
        .where(Knowledge.id == doc.kb_id)
    ).one()
    run = Run(
        document_id=doc.id,
        kb_id=doc.kb_id,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        source_batch_id=batch,
        run_seq=previous.run_seq + 1 if previous else 1,
        trace_id=trace[0] if trace else None,
        parent_span_id=trace[1] if trace else None,
    )
    db.add(run)
    db.flush([run])
    db.add_all(Stage(run_id=run.run_id, stage_code=key) for key in MAIN_STAGES)


def dispatch_error(db: Session, doc: Document, batch: str, unpublished: bool) -> None:
    run = _find(db, doc, batch)
    if not run or run.document_status != "pending":
        return
    if unpublished:
        _stop(db, run, "failed", "KB_TASK_DISPATCH_FAILED")
    elif run.task_status == "pending":
        _task(run, "dispatch_unknown")
        run.status_detail = "dispatch_unknown"
        _save(db, run)


def pickup(db: Session, doc: Document, batch: str, *, wiki_version: int | None) -> Attempt | None:
    run = _find(db, doc, batch)
    if not run or run.document_status not in {"pending", "processing", "failed"}:
        return None
    if run.document_status != "processing":
        now = utcnow_naive()
        _move(run, "processing")
        run.attempt += 1
        if run.task_status == "failed":
            run.task_status = "pending"  # 原执行器再次接管，开始新的实际尝试
        _task(run, "active")
        run.started_at = run.started_at or now
        run.ingest_finished_at = run.error_code = run.status_detail = None
        run.wiki_version = wiki_version
        run.current_stage = "parse"
        for key, stage in _all(db, run).items():
            if key == "parse":
                _start(stage, now)
            elif stage.status != "pending":
                stage.status = "pending"
                stage.started_at = stage.ended_at = stage.error_code = None
        _save(db, run)
    return Attempt(run.run_id, run.attempt, run.trace_id, run.parent_span_id)


def phase(
    db: Session,
    attempt: Attempt,
    code: str,
    at: datetime,
    *,
    end: datetime | None = None,
    error: bool = False,
    blocking: bool = False,
) -> None:
    """独立的短事务。只更新本次仍在处理的轮次，不锁文档或知识库。"""
    values = {"revision": Run.revision + 1}
    if code == "chunking":
        values["current_stage"] = code
    elif code == "multimodal" and end is None and blocking:
        # 仅音视频转写等占用主流程的调用可切换主阶段。嵌入图片不覆盖分块。
        values["current_stage"] = case(
            (Run.current_stage == "parse", "multimodal"),
            else_=Run.current_stage,
        )
    run = db.scalar(
        update(Run)
        .where(
            Run.run_id == attempt.run_id,
            Run.attempt == attempt.number,
            Run.document_status == "processing",
        )
        .values(**values)
        .returning(Run)
    )
    if run is None:
        return
    stages = _all(db, run)
    if code == "chunking" and stages["parse"].status == "running":
        _end(stages["parse"], at, "succeeded")
    stage = stages[code]
    _start(stage, at)
    if end is not None:
        _end(
            stage,
            end,
            "failed" if error else "succeeded",
            "KB_MEDIA_PROCESSING_FAILED" if error else None,
        )


def first_chunk(db: Session, doc: Document, batch: str) -> None:
    run = _find(db, doc, batch)
    if run and run.document_status == "processing":
        stage = db.get(Stage, (run.run_id, "indexing"))
        if stage.status == "pending":
            _start(stage, utcnow_naive())
            _save(db, run)


def seal(db: Session, doc: Document, batch: str, *, media_enabled: bool, index_work: bool) -> None:
    run = _find(db, doc, batch)
    if not run or run.document_status != "processing":
        return
    now = utcnow_naive()
    stages = _all(db, run)
    for key in ("parse", "chunking"):
        stage = stages[key]
        if stage.status == "running":
            _end(stage, now, "succeeded")
        elif stage.status == "pending":
            _end(stage, now, "unrecorded")
    media = stages["multimodal"]
    if media.status == "pending":
        _end(media, now, "skipped" if media_enabled else "disabled")
    index = stages["indexing"]
    if index.status == "pending":
        if index_work:
            _start(index, now)
        else:
            _end(index, now, "skipped")
    _move(run, "finalizing")
    _task(run, "completed")
    run.current_stage = "indexing"
    run.status_detail = "retry_wait" if index.status == "retry_wait" else None
    _save(db, run)


def resume_index(db: Session, doc: Document, batch: str) -> None:
    run = _find(db, doc, batch)
    if not run or run.document_status != "failed" or run.current_stage != "indexing":
        return
    _move(run, "finalizing")
    run.ingest_finished_at = run.error_code = run.status_detail = None
    stages = _all(db, run)
    _start(stages["indexing"], utcnow_naive())
    stages["postprocess"].status = "pending"
    _save(db, run)


def index_receipts(db: Session, doc: Document, rows) -> None:
    """一个索引批次最多更新一次摘要，不为正常的逐块成功回执写进度。"""
    batch = doc.active_batch_id
    if not batch:
        return
    relevant = [
        row
        for row in rows
        if (row.batch_id == batch or row.deleted)
        and (row.index_attempts > 1 or row.index_status == "pending")
    ]
    if not relevant:
        return
    run = _find(db, doc, batch)
    if not run or run.document_status not in {"processing", "finalizing"}:
        return
    stage = db.get(Stage, (run.run_id, "indexing"))
    waiting = any(row.index_status == "pending" for row in relevant)
    status = "retry_wait" if waiting else "running"
    attempts = max(stage.attempt_count, *(row.index_attempts for row in relevant))
    if stage.status == status and stage.attempt_count == attempts:
        return
    stage.attempt_count = attempts
    stage.status = status
    if run.document_status == "finalizing":
        run.status_detail = "retry_wait" if waiting else None
    _save(db, run)


def complete(db: Session, doc: Document, batch: str) -> None:
    run = _find(db, doc, batch)
    if not run or run.document_status != "finalizing":
        return
    now = utcnow_naive()
    _move(run, "completed")
    run.current_stage = run.status_detail = None
    run.ingest_finished_at = now
    stages = _all(db, run)
    if stages["indexing"].status in OPEN_STAGES:
        _end(stages["indexing"], now, "succeeded")
    post = stages["postprocess"]
    if any(s.startswith("wiki") for s in doc.pending_handoffs):
        post.started_at = now
    else:
        _end(post, now, "disabled" if not run.wiki_version else "skipped")
    _save(db, run)


def _stop(db: Session, run: Run, status: str, error: str | None) -> None:
    now = utcnow_naive()
    _move(run, status)
    _task(run, "cancelled" if status == "deleting" else status)
    run.status_detail = None
    run.ingest_finished_at = now
    run.error_code = error
    for name, stage in _all(db, run).items():
        if stage.status not in OPEN_STAGES:
            continue
        if status == "failed" and name == run.current_stage:
            _end(stage, now, "failed", error)
        elif stage.started_at:
            _end(stage, now, "cancelled")
        else:
            _end(stage, now, "not_run")
    _save(db, run)


def fail(db: Session, doc: Document, batch: str, code: str) -> None:
    run = _find(db, doc, batch)
    if run and run.document_status in IN_FLIGHT:
        _stop(db, run, "failed", code)


def cancel(db: Session, doc: Document, *, deleting: bool = False) -> None:
    if deleting:
        run = db.scalar(
            select(Run).where(Run.document_id == doc.id).order_by(Run.run_seq.desc()).limit(1)
        )
    else:
        run = _find(db, doc, doc.active_batch_id)
    if run and run.document_status in IN_FLIGHT:
        _stop(db, run, "deleting" if deleting else "cancelled", None)
    elif deleting and run and run.document_status != "deleting":
        _move(run, "deleting")
        _save(db, run)


def supersede(db: Session, document_ids: list[uuid.UUID]) -> None:
    """换模型清空进度时，列表不能把旧结果误当作下一批的进度。"""
    latest = (
        select(Run.run_id)
        .where(Run.document_id.in_(document_ids))
        .distinct(Run.document_id)
        .order_by(Run.document_id, Run.run_seq.desc())
    )
    db.execute(
        update(Run)
        .where(Run.run_id.in_(latest))
        .values(status_detail="superseded", revision=Run.revision + 1)
        .execution_options(synchronize_session=False)
    )
