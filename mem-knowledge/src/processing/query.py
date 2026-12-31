"""只读当前轮次和已存在的交接结果。列表按页查询，不调用远程服务。"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import String, and_, case, cast, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ..api.dependencies import Principal
from ..api.schemas.processing import (
    DocumentTrace,
    FAQBatchTrace,
    PostprocessDetails,
    ProcessingStage,
    ProcessingState,
    WikiPageTrace,
)
from ..models.owned import (
    Chunk,
    Document,
    WikiDocumentPageTask,
    WikiDocumentState,
    WikiFAQ,
    WikiPage,
)
from ..models.owned import DocumentProcessingRun as Run
from ..models.owned import DocumentProcessingStage as Stage
from ..models.owned import WikiFAQGenerationJob as Job
from ..models.owned import WikiPageVersion as Version
from ..rag.faq.contracts import readable_faq_text
from ..utils.datetime_utils import to_iso_z, utcnow_naive
from .state import CHILD_STAGES, MAIN_STAGES, OPEN_STAGES, WIKI_STAGES


def elapsed(
    start: datetime | None, end: datetime | None, *, on_timeline: bool = False,
) -> int | None:
    if start is None or end is None or end < start:
        return None
    if on_timeline:
        # 主阶段和整轮共用 UTC 毫秒刻度，保证相邻区间共用端点。明细按各自实际跨度计时。
        start = start.replace(microsecond=start.microsecond // 1000 * 1000)
        end = end.replace(microsecond=end.microsecond // 1000 * 1000)
    return (end - start) // timedelta(milliseconds=1)


def _stage(
    code: str,
    status: str = "unrecorded",
    start=None,
    end=None,
    attempts: int = 0,
    error: str | None = None,
) -> ProcessingStage:
    return ProcessingStage(
        code=code,
        status=status,
        started_at=to_iso_z(start),
        ended_at=to_iso_z(end),
        duration_ms=elapsed(start, end, on_timeline=code in MAIN_STAGES),
        attempt_count=attempts,
        error_code=error,
    )


def _stored(stage: Stage) -> ProcessingStage:
    return _stage(
        stage.stage_code,
        stage.status,
        stage.started_at,
        stage.ended_at,
        stage.attempt_count,
        stage.error_code,
    )


def _summary(statuses: set[str]) -> str:
    if not statuses:
        return "skipped"
    for status in ("running", "retry_wait", "pending", "unrecorded"):
        if status in statuses:
            return status
    if "partial_failed" in statuses or {"failed", "succeeded"} <= statuses:
        return "partial_failed"
    for status in ("failed", "cancelled", "succeeded", "skipped"):
        if status in statuses:
            return status
    return "disabled"


def _scope(model, principal: Principal | Run, kb_id: UUID):
    return (
        model.kb_id == kb_id,
        model.workspace_id == principal.workspace_id,
        model.tenant_id == principal.tenant_id,
    )


def _first_publish_source():
    """共享页仅关联实际参与首次发布的文档及版本，更新页不借用首发问答。"""
    task = WikiDocumentPageTask
    source = func.jsonb_build_object(
        "document_id", cast(task.document_id, String), "version", task.requested_version,
    )
    return and_(
        Version.wiki_page_id == task.page_id,
        Version.page_version == 1,
        Version.published_sources.contains(func.jsonb_build_array(source)),
    )


def read_postprocess(
    db: Session, principal: Principal | Run, kb_id: UUID, runs, *, diagnostics=None,
):
    """只匹配本篇本版本参与的首发快照，整页两次批量读取，无逐任务 I/O。"""
    if not runs:
        return {}
    wiki_rows = db.execute(
        select(
            WikiDocumentState.document_id,
            WikiDocumentState.source_task_id,
            WikiDocumentState.requested_version,
            WikiDocumentState.status,
            WikiDocumentState.stage,
            WikiDocumentState.failure_attempt,
            WikiDocumentState.updated_at,
            WikiDocumentState.error_code,
            Document.pending_handoffs,
        )
        .join(Document, Document.id == WikiDocumentState.document_id)
        .where(
            *_scope(WikiDocumentState, principal, kb_id), WikiDocumentState.document_id.in_(runs)
        )
    )
    matched = {}
    for row in wiki_rows:
        run = runs[row.document_id]
        if (
            run.wiki_version == row.requested_version
            and run.source_batch_id.partition(":")[2] == row.source_task_id
        ):
            matched[row.document_id] = row
    if not matched:
        return {}
    task = WikiDocumentPageTask
    # 仅在详细追踪结算时附带失败的真实业务码和最大尝试数，不改变列表查询。
    extra = () if diagnostics is None else (
        func.max(Job.error_code).filter(Job.status == "failed").label("job_error"),
        func.max(task.error_code).filter(task.status == "failed").label("page_error"),
        func.max(task.failure_attempt).filter(task.status == "failed").label("page_attempts"),
    )
    # 左连接保留未发布或失败的页面。列表只读取分组状态，不读取标题和问题。
    task_rows = db.execute(
        select(
            task.document_id,
            task.status.label("page_status"),
            Job.status,
            func.min(Job.created_at).label("started"),
            func.max(Job.updated_at).label("ended"),
            func.max(Job.failure_attempt).label("failures"),
            *extra,
        )
        .select_from(task)
        .outerjoin(Version, and_(*_scope(Version, principal, kb_id), _first_publish_source()))
        .outerjoin(Job, and_(
            *_scope(Job, principal, kb_id),
            Job.wiki_page_id == task.page_id,
            Job.trigger_kind == "first_publish",
            Job.source_snapshot_id == Version.id,
        ))
        .where(
            *_scope(task, principal, kb_id),
            tuple_(task.document_id, task.requested_version).in_(
                [(row.document_id, row.requested_version) for row in matched.values()]
            ),
            task.operation == "upsert",
            task.status != "superseded",
        )
        .group_by(task.document_id, task.status, Job.status)
    )
    pages = defaultdict(set)
    jobs = defaultdict(list)
    for row in task_rows:
        pages[row.document_id].add(row.page_status)
        if diagnostics is not None:
            diagnostics[row.document_id].append(row)
        if row.status:
            jobs[row.document_id].append(row)
    return {doc_id: (row, pages[doc_id], jobs[doc_id]) for doc_id, row in matched.items()}


def _task_times(status: str, created: datetime, updated: datetime) -> dict:
    """从任务创建到终态更新时间，保留等待时间。进行中由前端据服务端时间计时。"""
    end = None if status in OPEN_STAGES else updated
    return {
        "started_at": to_iso_z(created),
        "ended_at": to_iso_z(end),
        "duration_ms": elapsed(created, end),
    }


async def _postprocess_details(
    db: AsyncSession, principal: Principal, kb_id: UUID, run: Run,
) -> PostprocessDetails:
    """仅在单篇 Trace 中批量读取，按页面任务和 FAQ 任务分别计时。"""
    task, wiki = WikiDocumentPageTask, WikiDocumentState
    query = (
        select(
            task.page_id, WikiPage.title, task.status, task.created_at, task.updated_at,
            Job.id.label("job_id"), Version.title.label("source_title"),
            Job.status.label("job_status"), Job.created_at.label("job_created"),
            Job.updated_at.label("job_updated"), WikiFAQ.standard_question,
        )
        .select_from(task)
        .join(wiki, wiki.document_id == task.document_id)
        .join(WikiPage, WikiPage.id == task.page_id)
        .outerjoin(Version, and_(*_scope(Version, principal, kb_id), _first_publish_source()))
        .outerjoin(Job, and_(
            *_scope(Job, principal, kb_id),
            Job.wiki_page_id == task.page_id,
            Job.trigger_kind == "first_publish",
            Job.source_snapshot_id == Version.id,
        ))
        .outerjoin(WikiFAQ, and_(
            *_scope(WikiFAQ, principal, kb_id),
            Job.status == "succeeded",
            WikiFAQ.wiki_page_id == task.page_id,
            WikiFAQ.generation_job_id == Job.id,
            WikiFAQ.generated_wiki_snapshot_id == Version.id,
            WikiFAQ.origin == "auto",
            WikiFAQ.deleted_at.is_(None),
        ))
        .where(
            *_scope(task, principal, kb_id),
            *_scope(wiki, principal, kb_id),
            *_scope(WikiPage, principal, kb_id),
            task.document_id == run.document_id,
            task.requested_version == run.wiki_version,
            wiki.requested_version == task.requested_version,
            wiki.source_task_id == run.source_batch_id.partition(":")[2],
            task.operation == "upsert",
            task.status != "superseded",
        )
        .order_by(task.created_at, task.page_id, WikiFAQ.created_at, WikiFAQ.id)
    )
    pages: dict[UUID, WikiPageTrace] = {}
    batches: dict[UUID, FAQBatchTrace] = {}
    for row in await db.execute(query):
        if row.page_id not in pages:
            pages[row.page_id] = WikiPageTrace(
                page_id=row.page_id, title=row.title, status=row.status,
                **_task_times(row.status, row.created_at, row.updated_at),
            )
        if row.job_id is None:
            continue
        if row.job_id not in batches:
            batches[row.job_id] = FAQBatchTrace(
                job_id=row.job_id, page_id=row.page_id, title=row.source_title,
                status=row.job_status,
                **_task_times(row.job_status, row.job_created, row.job_updated),
            )
        if row.standard_question:
            batches[row.job_id].questions.append(readable_faq_text(row.standard_question))
    return PostprocessDetails(wiki_pages=list(pages.values()), faq_batches=list(batches.values()))


def _wiki_children(stage: Stage, related) -> list[ProcessingStage]:
    if related is None:
        return [_stage(key) for key in WIKI_STAGES]
    state, pages, jobs = related
    wiki_status = {"ready": "succeeded"}.get(state.status, state.status)
    if wiki_status not in (*OPEN_STAGES, "succeeded", "skipped", "failed", "cancelled"):
        wiki_status = "unrecorded"
    # 原 Wiki 结算时单页失败也会将来源置为 failed。只在本轮有成功产出时细分。
    if wiki_status in {"succeeded", "failed"} and "failed" in pages:
        wiki_status = "partial_failed" if "succeeded" in pages else "failed"
    if (
        state.stage == "waiting_wiki"
        and not any(item.startswith("wiki") for item in state.pending_handoffs)
        and wiki_status == "pending"
    ):
        wiki_status = "skipped"
    wiki_end = state.updated_at if wiki_status not in OPEN_STAGES else None
    wiki_error = None
    if wiki_status in {"failed", "partial_failed"}:
        wiki_error = (
            "WIKI_MODEL_TIMEOUT"
            if state.error_code in {"WIKI_MODEL_TIMEOUT", "KB_WIKI_MODEL_TIMEOUT"}
            else "KB_WIKI_PROCESSING_FAILED"
        )
    wiki = _stage(
        "wiki",
        wiki_status,
        stage.started_at,
        wiki_end,
        state.failure_attempt + int(wiki_status in {"running", "succeeded"}),
        wiki_error,
    )
    if (
        not pages
        and state.stage in {"waiting_source", "waiting_wiki", "map_pending", "materials"}
        and wiki_status in (*OPEN_STAGES, "failed")
    ):
        # 页面计划生成前，沿用本轮来源的等待、执行、重试或失败状态。
        wiki.children = [_stage(
            "wiki_map", wiki_status, stage.started_at, wiki_end, wiki.attempt_count, wiki_error,
        )]
    if jobs:
        faq_status = _summary({item.status for item in jobs})
        faq_end = None if faq_status in OPEN_STAGES else max(j.ended for j in jobs)
        faq = _stage(
            "faq",
            faq_status,
            min(j.started for j in jobs),
            faq_end,
            max(j.failures + int(j.status in {"running", "succeeded"}) for j in jobs),
            "KB_FAQ_PROCESSING_FAILED" if faq_status in {"failed", "partial_failed"} else None,
        )
    else:
        faq = _stage(
            "faq",
            "pending"
            if wiki_status in OPEN_STAGES
            else "not_run"
            if wiki_status in {"failed", "cancelled"}
            else "skipped",
        )
    return [wiki, faq]


def postprocess_stage(
    stage: Stage, related, graph: Stage | None, *, wiki_enabled: bool,
) -> ProcessingStage:
    if stage.status not in OPEN_STAGES or (not stage.started_at and related is None):
        result = _stored(stage)
        result.children = [_stage(key, stage.status) for key in CHILD_STAGES]
        return result
    children = (
        _wiki_children(stage, related) if wiki_enabled
        else [_stage(key, "disabled") for key in WIKI_STAGES]
    )
    # 图谱只有实际交接时才写阶段表。未交接的轮次不创建任务或计入耗时。
    children.append(_stored(graph) if graph is not None else _stage("graph", "disabled"))
    status = _summary({item.status for item in children} - {"not_run"})
    end = None
    if status not in (*OPEN_STAGES, "unrecorded"):
        ends = (item.ended_at for item in children if item.ended_at)
        end = max((datetime.fromisoformat(t).replace(tzinfo=None) for t in ends), default=None)
    result = _stage(
        "postprocess", status, stage.started_at, end, max(c.attempt_count for c in children),
        next((c.error_code for c in children if c.status in {"failed", "partial_failed"}), None),
    )
    result.children = children
    return result


def sealed_index_failure():
    """仅接受当前来源批次已封口、旧进度已结算的索引失败。另须核对失败分块。"""
    return and_(
        Run.document_status == "finalizing",
        Document.active_batch_id == Run.source_batch_id,
        Document.active_batch_sealed_at.is_not(None),
        Document.run == 0,
        Document.progress < 0,
    )


def _legacy_ingest_end(run: Run, begin: datetime | None, seconds: float | None) -> datetime | None:
    # 旧执行器用文档的开始时间计算入库秒数，和轮次的接管时间可能相差几毫秒。
    if not begin or begin < run.queued_at or not run.started_at or not seconds or seconds <= 0:
        return None
    try:
        end = begin + timedelta(seconds=seconds)
    except (OverflowError, ValueError):
        return None
    return end if run.started_at <= end <= utcnow_naive() else None


async def _read(
    db: AsyncSession, principal: Principal, kb_id: UUID, ids: list[UUID], *, detail: bool
):
    if not ids:
        return {}
    latest = (
        select(Run.run_id)
        .where(*_scope(Run, principal, kb_id), Run.document_id.in_(ids))
        .distinct(Run.document_id)
        .order_by(Run.document_id, Run.run_seq.desc())
    )
    # 兼容只结算旧字段的索引回执。仅在同一批次已经封口且明确失败时核对失败块，
    # 不把派发待确认、索引重试或上一轮失败投影到当前轮次，也不在读取时补写状态。
    legacy_failure = sealed_index_failure()
    failed_chunks = select(Chunk.index_attempts).where(
        Chunk.knowledge_id == kb_id,
        Chunk.document_id == Run.document_id,
        Chunk.batch_id == Run.source_batch_id,
        Chunk.index_status == "failed",
    )
    if detail:
        # 仅对抽屉中的索引行聚合一次。多块并行时取最多尝试次数，不累加分块数。
        attempts = failed_chunks.with_only_columns(func.max(Chunk.index_attempts))
        failed_receipt = case(
            (and_(legacy_failure, Stage.stage_code == "indexing"), attempts.scalar_subquery())
        )
    else:
        failed_receipt = case((legacy_failure, failed_chunks.exists()), else_=False)
    # 旧索引器在同一事务中记录已完成批次并清空活动批次，但可能没有更新轮次表。
    # 旧 Wiki 仍会改写 progress，不能用 progress == 1 或仅凭已生成分块判断成功。
    legacy_success = and_(
        Run.document_status == "finalizing",
        Run.task_status == "completed",
        Run.current_stage == "indexing",
        Document.last_completed_batch_id == Run.source_batch_id,
        Document.active_batch_id.is_(None),
        Document.run == 0,
        Document.progress >= 0,
    )
    query = (
        select(
            Run, Stage, failed_receipt, legacy_success,
            Document.process_begin_at, Document.process_duration,
        )
        .join(Document, and_(Document.id == Run.document_id, Document.kb_id == kb_id))
        .join(Stage, Stage.run_id == Run.run_id)
        .where(
            Run.run_id.in_(latest),
            Document.chunks_delete_requested_at.is_(None),
            Run.document_status != "deleting",
            Run.status_detail.is_distinct_from("superseded"),
        )
    )
    if not detail:
        query = query.where(Stage.stage_code.in_(("postprocess", "graph")))
    runs, stages = {}, defaultdict(dict)
    index_failures = {}
    completed: dict[UUID, datetime | None] = {}
    for run, stage, failed, success, begin, seconds in await db.execute(query):
        runs[run.document_id] = run
        stages[run.document_id][stage.stage_code] = stage
        if success and stage.stage_code == "postprocess":
            completed[run.document_id] = _legacy_ingest_end(run, begin, seconds)
        if detail and failed is not None:
            index_failures[run.document_id] = failed
        elif not detail and failed:
            index_failures[run.document_id] = None
    # 部分执行进程只留下分块回执。已有鉴权查询发现确证的失败时，
    # 仅将本轮标识交给观测端，不在读取事务中回写状态、调用模型或请求 Langfuse。
    if index_failures and (notify := db.info.get("trace_index_receipts")):
        notify({
            r.run_id: r.revision for key, r in runs.items()
            if key in index_failures and r.trace_id and r.parent_span_id
        })
    post = await db.run_sync(
        read_postprocess,
        principal,
        kb_id,
        {
            key: run
            for key, run in runs.items()
            if (run.document_status == "completed" or key in completed)
            and run.wiki_version is not None
            and stages[key]["postprocess"].status in OPEN_STAGES
        },
    )
    result = {}
    for key, run in runs.items():
        main = stages[key]
        ingest_end = completed.get(key, run.ingest_finished_at)
        post_stage = main["postprocess"]
        if key in completed and post_stage.status == "pending" and not post_stage.started_at:
            # 使用临时阶段计算已有交接结果，不修改会话中的持久化对象。
            post_status = "pending"
            if run.wiki_version is None and "graph" not in main:
                post_status = "disabled"
            elif not ingest_end and key not in post:
                post_status = "unrecorded"
            post_stage = Stage(
                stage_code="postprocess", started_at=ingest_end, attempt_count=0,
                status=post_status,
            )
        last = postprocess_stage(
            post_stage, post.get(key), main.get("graph"),
            wiki_enabled=run.wiki_version is not None,
        )
        status = "completed" if key in completed else run.document_status
        detail_code = None if key in completed else run.status_detail
        if key in index_failures:
            status = "failed"
            detail_code = None
            last = _stage("postprocess", "not_run")
            last.children = [_stage(code, "not_run") for code in CHILD_STAGES]
        elif status == "completed":
            detail_code = next((
                f"{child.code}_{outcome}"
                for outcome in ("failed", "partial_failed")
                for child in last.children if child.status == outcome
            ), detail_code)
        state = ProcessingState(
            run_id=run.run_id,
            run_seq=run.run_seq,
            revision=run.revision,
            document_status=status,
            current_stage=None if key in completed else run.current_stage,
            status_detail=detail_code,
            postprocess_status=last.status,
            postprocess_states={child.code: child.status for child in last.children},
        )
        result[key] = run, state, main, last, index_failures.get(key), ingest_end
    return result


async def append_states(
    db: AsyncSession, principal: Principal, kb_id: UUID, items: list[dict]
) -> None:
    data = await _read(
        db, principal, kb_id, [UUID(str(item["id"])) for item in items], detail=False
    )
    for item in items:
        match = data.get(UUID(str(item["id"])))
        item["processing_state"] = match[1].model_dump(mode="json") if match else None


def _attach_wiki_map(post: ProcessingStage, details: PostprocessDetails) -> None:
    """Map 计入首个有效页面任务创建前的等待、提取、规划和重试。"""
    wiki = next((child for child in post.children if child.code == "wiki"), None)
    if not wiki or not wiki.started_at or not details.wiki_pages:
        return
    # 页面按创建时间排序，查询已校验来源任务、版本、租户和空间。页面失败不反推 Map 失败。
    boundary = details.wiki_pages[0].started_at
    if not boundary:
        return
    start, end = datetime.fromisoformat(wiki.started_at), datetime.fromisoformat(boundary)
    if end < start or (wiki.ended_at and end > datetime.fromisoformat(wiki.ended_at)):
        return
    wiki.children = [_stage("wiki_map", "succeeded", start, end, wiki.attempt_count)]


async def document_trace(
    db: AsyncSession, principal: Principal, kb_id: UUID, document_id: UUID
) -> tuple[DocumentTrace, str | None]:
    data = await _read(db, principal, kb_id, [document_id], detail=True)
    if not data:
        return DocumentTrace(
            server_time=to_iso_z(utcnow_naive()), stages=[_stage(key) for key in MAIN_STAGES],
        ), None
    run, state, stages, post, failed_attempts, ingest_end = data[document_id]
    details = PostprocessDetails()
    if (
        state.document_status == "completed"
        and run.wiki_version is not None
        and (post.started_at or run.document_status == "finalizing")
        and post.status not in {"disabled", "not_run", "unrecorded"}
    ):
        details = await _postprocess_details(db, principal, kb_id, run)
        _attach_wiki_map(post, details)
    total_end = ingest_end
    if post.status in (*OPEN_STAGES, "unrecorded"):
        total_end = None
    elif post.ended_at:
        total_end = datetime.fromisoformat(post.ended_at).replace(tzinfo=None)
    main = [_stored(stages[key]) for key in MAIN_STAGES[:-1]]
    error_code = run.error_code
    if run.document_status == "finalizing" and state.document_status == "completed":
        index = stages["indexing"]
        if index.status in OPEN_STAGES:
            main[MAIN_STAGES.index("indexing")] = _stage(
                "indexing", "succeeded", index.started_at, ingest_end, index.attempt_count,
            )
    if run.document_status == "finalizing" and state.document_status == "failed":
        error_code = "KB_INDEX_WRITE_FAILED"
        index = next(item for item in main if item.code == "indexing")
        index.status, index.error_code = "failed", error_code
        index.attempt_count = max(index.attempt_count, failed_attempts or 0)
    return DocumentTrace(
        **state.model_dump(),
        server_time=to_iso_z(utcnow_naive()),
        task_status=run.task_status,
        queued_at=to_iso_z(run.queued_at),
        started_at=to_iso_z(run.started_at),
        ingest_finished_at=to_iso_z(ingest_end),
        queue_duration_ms=elapsed(run.queued_at, run.started_at),
        ingest_duration_ms=elapsed(run.started_at, ingest_end, on_timeline=True),
        total_duration_ms=elapsed(run.started_at, total_end, on_timeline=True),
        error_code=error_code,
        trace_status="disabled" if not run.trace_id else "syncing",
        stages=main + [post],
        postprocess_details=details,
    ), run.trace_id
