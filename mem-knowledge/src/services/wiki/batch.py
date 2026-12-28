"""按库领取文档；共享页面计划，分别提交来源与进度。"""

import asyncio
import logging
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import copy_context
from copy import deepcopy
from datetime import timedelta
from threading import BoundedSemaphore

from ...integrations.model.usage_context import bind_usage_context
from ...processing.links import wiki_observation
from ...processing.telemetry import note
from ...rag.wiki.config import BATCH_TASK, MAP_QUEUE, WikiDeferred, WikiError, WikiSuperseded
from ...rag.wiki.diagnostics import diagnostic_json, exception_details
from ...rag.wiki.identity import normalize_topic_name, topic_identity
from ...rag.wiki.planning import reconcile, reuse_qualified_legacy_pages, taxonomy
from ...rag.wiki.resolution import resolve_candidates
from ...repositories.wiki import claims, deliveries, failures, pages
from ...repositories.wiki.catalog import PageCatalog
from ...repositories.wiki.common import as_uuid, lock_documents, lock_knowledge
from . import execution
from .heartbeat import heartbeat
from .lease import map_batch_lease, map_lease, taxonomy_lease
from .runtime import transaction
from .wakeup import wake_batch

logger = logging.getLogger(__name__)

# 单篇计划必须原子写入，候选数超限的文档独占一段。
PLAN_TOPICS_PER_TRANSACTION = 64


def _fail_doc(session, doc, error, settings):
    row = claims.owned_round(session, doc)
    again = failures.map_failure(
        session, doc, error, settings, deferred=isinstance(error, WikiDeferred)
    )
    claims.ensure_live(row, claims.db_now(session))
    claims.release(row)
    if again:
        row.stage = "map_pending"
        row.next_retry_at = claims.db_now(session) + timedelta(
            seconds=settings.kb_wiki_retry_delay_seconds
        )
    return again


def _record(runtime, doc, exc):
    if isinstance(exc, WikiSuperseded):
        return "skipped"
    error = exc if isinstance(exc, WikiError) else WikiError("WIKI_EXECUTION_FAILED")
    error.diagnostics = {**exception_details(exc), **doc, "error_code": error.code}
    try:
        again = transaction(runtime, _fail_doc, doc, error, runtime.settings)
    except WikiSuperseded:
        return "skipped"
    status = "retry_wait" if again else "failed"
    logger.log(
        logging.WARNING if again else logging.ERROR,
        "Wiki Map 处理异常 status=%s %s", status, diagnostic_json(error.diagnostics),
    )
    return status


async def _read_batch(runtime, documents):
    slots = asyncio.Semaphore(runtime.settings.kb_wiki_parallelism)

    async def read(doc):
        async with slots:
            try:
                return await execution.read_sources(
                    runtime,
                    doc["kb_id"],
                    doc["document_id"],
                    delivery=doc,
                )
            except Exception as exc:
                return exc

    values = await asyncio.gather(*(read(doc) for doc, _ in documents))
    return {doc["document_id"]: value for (doc, _), value in zip(documents, values, strict=True)}


def _prepare(runtime, doc, snapshot, raw, ensure, ensure_batch, slots, check_deadline):
    def ensure_owned():
        ensure_batch()
        ensure()

    with bind_usage_context("document", doc["document_id"]), wiki_observation(
        runtime, doc, "wiki.map",
    ):
        if isinstance(raw, Exception):
            raise raw
        check_deadline()
        work = execution.extract_document(
            runtime, snapshot, raw, ensure_owned, slots, check_deadline=check_deadline,
        )
        work.pop("model", None)
        return work


def _plan_topics(runtime, items, context, check_deadline):
    # 批内用临时唯一句柄回填身份决定。各文档的 S/T 引用、摘要和证据仍保持原样。
    legacy_counts = Counter(topic_identity(p["kind"], p["name"]) for p in context["pages"])
    groups = {}
    model = None
    for doc, work in items:
        if not work["draft"]:
            continue
        snapshot = work["snapshot"]
        if snapshot["config_hash"] != context["config_hash"]:
            work["plan"] = WikiDeferred("WIKI_CONFIG_CHANGED")
            continue
        if model is None:
            check_deadline()
            model = execution.make_model(runtime, snapshot)
            model.check_deadline = check_deadline
        try:
            with bind_usage_context("document", doc["document_id"]):
                topics = resolve_candidates(model, snapshot, work["draft"]["topics"])
                if (
                    model.settings.kb_wiki_max_topics
                    and len(topics) > model.settings.kb_wiki_max_topics
                ):
                    raise WikiError("WIKI_TOPIC_BUDGET_EXCEEDED", retryable=False)
                work["draft"]["topics"] = topics
        except WikiError as exc:
            work["plan"] = exc
            continue
        for topic in work["draft"]["topics"]:
            identity = topic_identity(topic["kind"], topic["name"])
            # 历史同名多页可能按原文档的旧 canonical_key 区分。
            document_key = doc["document_id"] if legacy_counts[identity] > 1 else None
            key = (
                identity,
                topic.get("semantic_type"),
                document_key,
                topic.get("scope"),
                tuple(sorted(topic.get("aliases", ()))),
            )
            groups.setdefault(key, []).append((doc, work, topic))
    if not groups:
        return
    representatives = []
    members = {}
    for index, originals in enumerate(groups.values(), start=1):
        handle = f"T{index}"
        doc, work, first = originals[0]
        representative = deepcopy(first)
        representative.update(topic_ref=handle, source_refs=[f"S{index}"], merged_topic_refs=[])
        try:
            # 保留按文档消歧的历史规则，相同候选在同一批只查询一次目录。
            with bind_usage_context("document", doc["document_id"]):
                reconcile(
                    model, work["snapshot"], [representative], context, defer_legacy_reuse=True
                )
        except WikiError as exc:
            for _, failed_work, _ in originals:
                failed_work["plan"] = exc
            continue
        representatives.append(representative)
        members[handle] = [topic for _, _, topic in originals]
    if not representatives:
        return
    snapshot = next(
        work["snapshot"]
        for _, work in items
        if work["draft"] and work["snapshot"]["config_hash"] == context["config_hash"]
    )
    reuse_qualified_legacy_pages(representatives, context["pages"])
    known = [t for t in representatives if t.get("existing_page_id")]
    novel = [t for t in representatives if not t.get("existing_page_id")]
    planned = known + resolve_candidates(model, snapshot, novel)
    unique, by_identity = [], {}
    for topic in planned:
        identity = (
            topic.get("existing_page_id"),
            *topic_identity(topic["kind"], topic["name"]),
            topic.get("semantic_type"),
        )
        if identity in by_identity:
            by_identity[identity]["merged_topic_refs"].extend(
                [topic["topic_ref"], *topic["merged_topic_refs"]]
            )
        else:
            by_identity[identity] = topic
            unique.append(topic)
    planned = taxonomy(model, snapshot, unique, context)
    for topic in planned:
        for ref in [topic["topic_ref"], *topic.get("merged_topic_refs", [])]:
            for original in members[ref]:
                # 批内沿用代表标题时，另一种原文写法仍须随该文档进入页面别名。
                name = original["name"]
                if name != topic["name"] and normalize_topic_name(name) == normalize_topic_name(
                    topic["name"]
                ):
                    original["aliases"] = sorted({*original["aliases"], name})
                for key in (
                    "name",
                    "title",
                    "kind",
                    "semantic_type",
                    "category_path",
                    "existing_page_id",
                    "disambiguated",
                    "correct_type",
                ):
                    if key in topic:
                        original[key] = topic[key]


def _plan_segments(items):
    segment, count = [], 0
    for doc, work in sorted(items, key=lambda item: item[0]["document_id"]):
        size = len(work["draft"]["topics"]) if work["draft"] else 0
        if segment and count + size > PLAN_TOPICS_PER_TRANSACTION:
            yield segment
            segment, count = [], 0
        segment.append((doc, work))
        count += size
    if segment:
        yield segment


def _register_plans(session, kb_id, items, revision, *, has_next):
    knowledge, scope = lock_knowledge(session, kb_id)
    catalog = PageCatalog(session, knowledge.id)
    if catalog.revision() != revision:
        raise WikiDeferred("WIKI_TAXONOMY_CHANGED")
    # 在建立任何页面或子任务之前，以稳定顺序锁本段文档、再锁状态。
    # 提取期间被删除的文档单独跳过，不影响同批的其他文档。
    documents, states = lock_documents(
        session, kb_id, [doc["document_id"] for doc, _ in items], allow_missing=True,
    )
    result = {}
    registered = []
    for doc, work in items:
        try:
            with session.begin_nested():
                key = as_uuid(doc["document_id"])
                document = documents.get(key)
                row = claims.require_owned(session, document, states.get(key), doc)
                result[doc["document_id"]] = pages.fix_locked_plan(
                    session, knowledge, scope, document, row, doc,
                    work["draft"]["topics"] if work["draft"] else [],
                    work["input_hash"],
                    has_text=work["has_text"],
                    document_title=work["snapshot"]["title"], catalog=catalog,
                )
                claims.ensure_live(row, claims.db_now(session))
            registered.append(row)
        except WikiError as exc:
            result[doc["document_id"]] = exc
            # 保存点回滚不会撤销 Python 索引中的新增对象，重新读取本事务的有效页面。
            catalog = PageCatalog(session, knowledge.id)
    next_revision = catalog.revision() if has_next else None
    # 续租会跳过已锁状态。提交前复核整段，避免前面的文档在等待后续登记时过期。
    now = claims.db_now(session)
    for row in registered:
        try:
            claims.ensure_live(row, now)
        except WikiSuperseded as exc:
            # 本段回滚后仍有执行权的文档需要重新调度，不能一并标为失权。
            raise WikiDeferred(exc.code) from exc
    return result, next_revision


def _register_segments(runtime, kb_id, planning, revision, ensure_batch, ensure_directory):
    pending = [(doc, work) for doc, work in planning if work["plan"] is None]
    segments = list(_plan_segments(pending))
    for index, segment in enumerate(segments):
        ensure_batch()
        ensure_directory()
        plans, revision = transaction(
            runtime, _register_plans, kb_id, segment, revision, has_next=index + 1 < len(segments),
        )
        # 只有提交成功才回填本段。遇到段间版本变动时，已提交文档仍可继续交接。
        for doc, work in segment:
            work["plan"] = plans[doc["document_id"]]


def _commit_doc(session, doc, work):
    row = claims.owned_round(session, doc)
    pending = execution.finish_map(session, doc, work)
    messages = deliveries.register(session, doc["kb_id"], pending)
    claims.ensure_live(row, claims.db_now(session))
    if "pending" not in work and row.status != "failed":
        row.error_stage = row.error_code = None
    claims.release(row)
    reruns = pending if work.get("snapshot", {}).get("explicit_page_rerun") else []
    return messages, reruns


def run_batch(runtime, kb_id):
    settings = runtime.settings
    with map_batch_lease(
        runtime.redis.sync_client(), kb_id, settings.kb_wiki_batch_max_workers_per_kb,
    ) as ensure_batch:
        if ensure_batch is None:
            logger.info("Wiki Map 已达同库并发上限 kb_id=%s", kb_id)
            return {"documents": 0}
        docs = transaction(
            runtime, claims.claim, kb_id, settings.kb_wiki_batch_size,
            settings.kb_wiki_batch_max_chunks,
        )
        if docs:
            result = process_claimed(runtime, kb_id, docs, ensure_batch)
        else:
            logger.info("Wiki Map 无待领取文档 kb_id=%s", kb_id)
            result = {"documents": 0}

    # 空批也复查，避免最后一个名额释放前恰好有新文档因满额而暂缓唤醒。
    if transaction(runtime, claims.pending, kb_id):
        wake_batch(runtime, kb_id)
    elif not settings.wiki_recovery_enabled(kb_id):
        delay = transaction(runtime, claims.next_retry, kb_id)
        if delay is not None:
            # 仅用于巡检关闭时的兼容重试。不能与立即唤醒合并，否则那次
            # 消费可能早于本次退避到期，届时将无人再触发领取。
            execution.dispatcher(runtime).send_sync(
                BATCH_TASK, kwargs={"kb_id": str(kb_id)}, queue=MAP_QUEUE,
                countdown=int(delay) + 1,
            )
    return result


def process_claimed(runtime, kb_id, docs, ensure_batch):
    with heartbeat(runtime, claims.renew, docs, runtime.settings.wiki_map_hard_limit):
        return _process_batch(runtime, kb_id, docs, ensure_batch)


def _process_batch(runtime, kb_id, docs, ensure_batch):
    settings = runtime.settings
    logger.info("Wiki Map 已领取 kb_id=%s batch_id=%s documents=%d",
                kb_id, docs[0]["batch_id"], len(docs))
    ready, messages = [], []
    rerun_ids = set()
    outcomes = Counter()
    parallelism = min(settings.kb_wiki_batch_size, settings.kb_wiki_parallelism)
    slots = BoundedSemaphore(parallelism)
    # 给已有结果的落库和发布留出时间，不在软超时前启动新的模型请求。
    soft = settings.wiki_map_soft_limit
    settle_by = time.monotonic() + soft
    deadline = settle_by - min(30, soft / 10)

    def check_deadline():
        if time.monotonic() >= deadline:
            raise WikiError("WIKI_MAP_TIME_EXHAUSTED")

    with ExitStack() as leases, ThreadPoolExecutor(max_workers=parallelism) as pool:
        to_extract = []
        for doc in docs:
            try:
                ensure = leases.enter_context(
                    map_lease(
                        runtime.redis.sync_client(),
                        kb_id,
                        doc["document_id"],
                        doc["requested_version"],
                    )
                )
                snapshot = transaction(runtime, pages.load_map, doc)
                if snapshot["mapped"]:
                    pending = transaction(runtime, execution._pending, doc)
                    ready.append((doc, ensure, {"pending": pending}))
                else:
                    to_extract.append((doc, ensure, snapshot))
            except Exception as exc:
                outcomes[_record(runtime, doc, exc)] += 1
        reads = [(doc, snapshot) for doc, _, snapshot in to_extract]
        sources = runtime.run_async(lambda: _read_batch(runtime, reads)) if reads else {}
        jobs = []
        for doc, ensure, snapshot in to_extract:
            try:
                check_deadline()
                future = pool.submit(
                    copy_context().run, _prepare, runtime, doc, snapshot,
                    sources.pop(doc["document_id"]), ensure, ensure_batch, slots, check_deadline,
                )
                jobs.append((doc, ensure, future))
            except Exception as exc:
                outcomes[_record(runtime, doc, exc)] += 1
        for doc, ensure, future in jobs:
            try:
                ready.append((doc, ensure, future.result()))
            except Exception as exc:
                outcomes[_record(runtime, doc, exc)] += 1
        planning = [
            (doc, work) for doc, _, work in ready if "plan" in work and work["plan"] is None
        ]
        if planning:
            try:
                # 同库批次可以并行提取，等待目录轮到本批时复用已提取的素材。
                check_deadline()
                with taxonomy_lease(
                    runtime.redis.sync_client(), kb_id,
                    wait_seconds=max(0, deadline - time.monotonic()),
                ) as ensure_directory:
                    ensure_batch()
                    context = transaction(runtime, pages.load_batch_context, kb_id)
                    # 一次共享规划只记录一组模型调用，不向每份参与文档重复摊记。
                    with wiki_observation(
                        runtime, planning[0][0], "wiki.map", participants=[d for d, _ in planning],
                    ):
                        _plan_topics(runtime, planning, context, check_deadline)
                        failures = sum(isinstance(w["plan"], Exception) for _, w in planning)
                        note(
                            result="partial_failure" if failures else "planned",
                            outputs={"失败数": failures},
                        )
                    _register_segments(
                        runtime, kb_id, planning, context["revision"],
                        ensure_batch, ensure_directory,
                    )
            except Exception as exc:
                for _, work in planning:
                    if work["plan"] is None:
                        work["plan"] = exc
        reads = [
            (doc, work["snapshot"])
            for doc, _, work in ready
            if "plan" in work and not isinstance(work["plan"], Exception)
        ]
        sources = runtime.run_async(lambda: _read_batch(runtime, reads)) if reads else {}
        for doc, ensure, work in ready:
            try:
                if isinstance(work.get("plan"), Exception):
                    raise work["plan"]
                if "plan" in work:
                    current = sources.pop(doc["document_id"])
                    if isinstance(current, Exception):
                        raise current
                    work["materials"] = execution.prepare_materials(work, current)
                if time.monotonic() >= settle_by:
                    raise WikiError("WIKI_MAP_TIME_EXHAUSTED")
                ensure_batch()
                ensure()
                new_messages, reruns = transaction(runtime, _commit_doc, doc, work)
                messages.extend(new_messages)
                rerun_ids.update(reruns)
            except Exception as exc:
                outcomes[_record(runtime, doc, exc)] += 1
    from .delivery import rerun_page

    for page_id in sorted(rerun_ids - {msg["page_id"] for msg in messages}):
        try:
            rerun_page(runtime, kb_id, page_id)
        except WikiDeferred as exc:
            if exc.code != "WIKI_PAGE_BUSY":
                raise
    execution.publish_pages(
        runtime, kb_id, messages,
        deadline=settle_by if settings.wiki_recovery_enabled(kb_id) else None,
    )
    logger.info(
        "Wiki Map 已交接 kb_id=%s batch_id=%s documents=%d failed=%d retry_wait=%d "
        "skipped=%d page_messages=%d",
        kb_id, docs[0]["batch_id"], len(docs), outcomes["failed"], outcomes["retry_wait"],
        outcomes["skipped"], len(messages),
    )
    return {
        "documents": len(docs), "failed": outcomes["failed"], "page_messages": len(messages),
        **{key: outcomes[key] for key in ("retry_wait", "skipped") if outcomes[key]},
    }
