"""Stable page identities and atomic Map/Reduce publication."""

from __future__ import annotations

import logging

from sqlalchemy import delete, select, update

from ...models.owned import (
    WikiDocumentPageTask,
    WikiFolder,
    WikiPage,
    WikiPageLink,
    WikiPageSource,
)
from ...models.owned.wiki_faq import WikiPageVersion
from ...parser_configuration import to_runtime
from ...rag.wiki.config import (
    TERMINAL_TASK_STATUSES,
    TYPE_GROUP_NAMES,
    UNAVAILABLE_PAGE_CONTENT,
    WikiDeferred,
    WikiError,
    WikiSuperseded,
    fingerprint,
    generation_config_hash,
    normalize_name,
    read_wiki_config,
)
from ...rag.wiki.identity import (
    TOPIC_IDENTITY_VERSION,
    TOPIC_MAP_VERSION,
    same_name_target,
    topic_identity,
)
from ...rag.wiki.ontology import ONTOLOGY_VERSION
from ...rag.wiki.resolution import planned_ontology
from ..parser_configuration import document_configuration, knowledge_configuration
from .claims import db_now, ensure_live
from .common import (
    append_log,
    as_uuid,
    current_tasks,
    lock_document,
    lock_documents,
    lock_knowledge,
    require_round,
    settle_progress,
)
from .state import affected_page_ids, dirty_pages

logger = logging.getLogger(__name__)


def _can_reuse_plan(state):
    return state.plan_ready and (
        state.operation == "retract"
        or state.mapped_version == state.requested_version
        or (state.map_progress or {}).get("identity_version")
        in {TOPIC_IDENTITY_VERSION, TOPIC_MAP_VERSION}
    )


def load_map(session, delivery, *, failure_limit=None):
    knowledge, scope = lock_knowledge(session, delivery["kb_id"])
    parser_config = to_runtime(knowledge_configuration(knowledge))
    document, state = lock_document(session, delivery["kb_id"], delivery["document_id"])
    require_round(
        document,
        state,
        delivery["requested_version"],
        allow_inactive=delivery["operation"] == "retract",
    )
    batch_id = str(state.batch_id) if state.batch_id else None
    if state.task_id != delivery["task_id"] or batch_id != delivery.get("batch_id"):
        raise WikiSuperseded("WIKI_TASK_SUPERSEDED", retryable=False)
    if delivery.get("batch_id"):
        ensure_live(state, db_now(session))
    if state.operation != delivery["operation"]:
        raise WikiSuperseded("WIKI_OPERATION_SUPERSEDED", retryable=False)
    if state.status in {"ready", "skipped", "failed"}:
        raise WikiSuperseded("WIKI_ROUND_ALREADY_TERMINAL", retryable=False)
    # Map 已提交后仍可能等待 Reduce，重投不应消耗 Map 的 Worker 丢失预算。
    if (delivery.get("redelivered") and state.status == "running"
            and state.mapped_version != state.requested_version):
        state.failure_attempt += 1
        if failure_limit is not None and state.failure_attempt >= failure_limit:
            raise WikiError("WIKI_WORKER_LOSS_EXHAUSTED", retryable=False)
    if not state.source_ready and state.operation != "retract":
        raise WikiDeferred("WIKI_SOURCE_NOT_READY")
    config_hash = generation_config_hash(knowledge.llm_id, parser_config)
    if state.operation != "retract" and state.config_hash and state.config_hash != config_hash:
        raise WikiError("WIKI_CONFIG_CHANGED", retryable=False)
    state.config_hash = config_hash
    state.status = "running"
    state.publish_confirmed = True
    document.run = 1
    document.progress = max(0.0, state.last_progress)
    config = read_wiki_config(parser_config)
    return {
        **{k: str(v) for k, v in scope.items()},
        "document_id": str(document.id),
        "chunk_count": document.chunk_num,
        "title": document.file_name,
        "llm_id": str(knowledge.llm_id),
        "parser_config": to_runtime(document_configuration(document)),
        "language": config.language,
        "extract_prompt": config.extract_prompt,
        "config_hash": config_hash,
        "input_hash": state.input_hash,
        "plan_ready": _can_reuse_plan(state),
        "plan": load_plan(session, state),
        "reuse_candidate": bool(
            state.input_hash and not state.plan_ready
            and (state.map_progress or {}).get("identity_version") == TOPIC_MAP_VERSION
        ),
        "explicit_page_rerun": bool((state.map_progress or {}).get("explicit_page_rerun")),
        "mapped": state.mapped_version == state.requested_version,
        "requested_version": state.requested_version,
    }


def load_plan(session, state):
    """Rebuild stable handles from authoritative task rows, never progress JSON."""
    tasks = current_tasks(session, state)
    upserts = {task.page_id: task.planned_ontology for task in tasks if task.operation == "upsert"}
    topics, summary_id = [], None
    for page in session.scalars(
        select(WikiPage)
        .where(WikiPage.kb_id == state.kb_id, WikiPage.id.in_(upserts))
        .order_by(WikiPage.id)
    ):
        if page.page_type == "summary":
            summary_id = str(page.id)
        else:
            topics.append(
                {
                    "topic_ref": f"T{len(topics) + 1}",
                    "page_id": str(page.id),
                    "kind": page.page_type,
                    "title": page.title,
                    "name": page.title,
                    "aliases": page.aliases,
                    "scope": page.topic_scope,
                    **(upserts[page.id] or {}),
                }
            )
    return {"topics": topics, "summary_id": summary_id, "total": len(tasks)}


def _folder(session, scope, path):
    parent_id = None
    for name in path[:2]:
        normalized = normalize_name(name)
        if normalized in TYPE_GROUP_NAMES:
            continue
        folder = session.scalar(
            select(WikiFolder).where(
                WikiFolder.kb_id == scope["kb_id"],
                WikiFolder.parent_id == parent_id,
                WikiFolder.normalized_name == normalized,
            )
        )
        if folder is None:
            folder = WikiFolder(**scope, parent_id=parent_id, name=name, normalized_name=normalized)
            session.add(folder)
            session.flush()
        parent_id = folder.id
    return parent_id


def _assign_missing_folder(session, scope, page, candidate):
    if page.folder_id is None:
        if "category_path" not in candidate:
            raise WikiDeferred("WIKI_TAXONOMY_CHANGED", diagnostics={
                "stage": "taxonomy_register", "knowledge_id": str(scope["kb_id"]),
                "page_id": str(page.id),
                "error_message": "页面目录在规划后被移除，当前候选缺少分类结果，需要重新规划",
            })
        page.folder_id = _folder(session, scope, candidate["category_path"])
    return page


def _page_for_candidate(session, scope, candidate, document_id):
    name = normalize_name(candidate["name"])
    topic_scope = normalize_name(candidate["scope"])
    names = {name, *(normalize_name(v) for v in candidate["aliases"])}
    if candidate.get("existing_page_id"):
        lookup = select(WikiPage).where(
            WikiPage.id == as_uuid(candidate["existing_page_id"]),
            WikiPage.kb_id == scope["kb_id"], WikiPage.page_type != "summary",
        )
        if not candidate.get("correct_type"):
            lookup = lookup.where(WikiPage.page_type == candidate["kind"])
        page = session.scalar(lookup)
        if page is None:
            raise WikiDeferred("WIKI_IDENTITY_CHANGED")
        return _assign_missing_folder(session, scope, page, candidate)
    existing = []
    if not candidate.get("disambiguated"):
        lookup = select(WikiPage).where(
            WikiPage.kb_id == scope["kb_id"], WikiPage.page_type == candidate["kind"],
        )
        if semantic_type := candidate.get("semantic_type"):
            lookup = lookup.where(
                WikiPage.semantic_type.is_(None) | (WikiPage.semantic_type == semantic_type)
            )
        existing = list(session.scalars(lookup))
    matches = [
        page
        for page in existing
        if normalize_name(page.topic_scope) == topic_scope
        and names.intersection({page.normalized_name, *(normalize_name(v) for v in page.aliases)})
    ]
    identities = [{"page_id": str(page.id), "kind": page.page_type, "name": page.title,
                   "canonical_key": page.canonical_key} for page in existing]
    target = same_name_target(
        candidate, identities, kb_id=str(scope["kb_id"]), document_id=str(document_id),
    )
    if target is not None:
        page = next(page for page in existing if str(page.id) == target["page_id"])
        logger.info("Wiki 主题复用 knowledge_id=%s document_id=%s page_id=%s identity=%s",
                    scope["kb_id"], document_id, page.id,
                    topic_identity(candidate["kind"], candidate["name"]))
        return _assign_missing_folder(session, scope, page, candidate)
    if len(matches) == 1:
        return _assign_missing_folder(session, scope, matches[0], candidate)
    key = fingerprint([
        TOPIC_IDENTITY_VERSION, *topic_identity(candidate["kind"], candidate["name"]),
    ])
    page = session.scalar(
        select(WikiPage).where(WikiPage.kb_id == scope["kb_id"], WikiPage.canonical_key == key)
    )
    if page is None:
        page = WikiPage(
            **scope,
            canonical_key=key,
            title=candidate["name"],
            normalized_name=name,
            topic_scope=candidate["scope"],
            page_type=candidate["kind"],
            semantic_type=candidate.get("semantic_type"),
            ontology_version=ONTOLOGY_VERSION if candidate.get("semantic_type") else None,
            aliases=candidate["aliases"],
            folder_id=_folder(session, scope, candidate["category_path"]),
        )
        session.add(page)
        session.flush()
    return _assign_missing_folder(session, scope, page, candidate)


def fix_plan(
    session, delivery, candidates, input_hash, *, has_text, document_title,
    planning_revision=None,
):
    knowledge, scope = lock_knowledge(session, delivery["kb_id"])
    document, state = lock_document(session, delivery["kb_id"], delivery["document_id"])
    return fix_locked_plan(
        session, knowledge, scope, document, state, delivery, candidates, input_hash,
        has_text=has_text, document_title=document_title, planning_revision=planning_revision,
    )


def fix_locked_plan(
    session, knowledge, scope, document, state, delivery, candidates, input_hash, *,
    has_text, document_title, planning_revision=None,
):
    """调用方已按库、文档、状态的顺序锁定本次涉及的全部文档。"""
    require_round(document, state, delivery["requested_version"])
    parser_config = to_runtime(knowledge_configuration(knowledge))
    if state.plan_ready and state.input_hash != input_hash:
        raise WikiError("WIKI_SOURCE_CHANGED", retryable=False)
    if _can_reuse_plan(state):
        plan = load_plan(session, state)
        mapping = {}
        for candidate in candidates:
            if candidate.get("page_id"):
                fixed = [topic for topic in plan["topics"]
                         if topic["page_id"] == candidate["page_id"]]
                if len(fixed) != 1:
                    raise WikiDeferred("WIKI_PLAN_CHANGED")
                mapping[candidate["topic_ref"]] = fixed[0]["page_id"]
                continue
            names = {normalize_name(candidate["name"]),
                     *(normalize_name(alias) for alias in candidate["aliases"])}
            matches = [topic for topic in plan["topics"]
                       if topic["page_id"] == candidate.get("existing_page_id")]
            if not matches:
                target = same_name_target(
                    candidate, plan["topics"], kb_id=str(knowledge.id),
                    document_id=str(document.id),
                )
                if target is not None:
                    matches = [target]
            if not matches:
                matches = [topic for topic in plan["topics"] if (
                    topic["kind"] == candidate["kind"]
                    and normalize_name(topic["scope"]) == normalize_name(candidate["scope"])
                    and names & {normalize_name(topic["title"]),
                                 *(normalize_name(alias) for alias in topic["aliases"])}
                )]
            if len(matches) != 1:
                raise WikiDeferred("WIKI_PLAN_CHANGED")
            if candidate.get("topic_ref"):
                mapping[candidate["topic_ref"]] = matches[0]["page_id"]
        return {**plan, "topic_pages": mapping}
    if document.file_name != document_title:
        raise WikiDeferred("WIKI_SOURCE_CHANGED")
    if state.config_hash != generation_config_hash(knowledge.llm_id, parser_config):
        raise WikiDeferred("WIKI_CONFIG_CHANGED")
    if state.mapped_version == state.requested_version:
        raise WikiSuperseded("WIKI_MAP_ALREADY_COMMITTED", retryable=False)
    if planning_revision is not None:
        current_revision = planning_context(session, knowledge.id)["revision"]
        if current_revision != planning_revision:
            raise WikiDeferred("WIKI_TAXONOMY_CHANGED", diagnostics={
                "stage": "taxonomy_register", "knowledge_id": str(knowledge.id),
                "document_id": delivery["document_id"], "expected_revision": planning_revision,
                "current_revision": current_revision,
                "error_message": "模型规划期间目录结构或页面归属已变化，需要重新读取目录规划",
            })
    topics, topic_pages = [], {}
    ontology_by_page = {}
    new_ids = set()
    if has_text:
        summary_key = f"summary:{document.id}"
        summary = session.scalar(
            select(WikiPage).where(
                WikiPage.kb_id == knowledge.id, WikiPage.canonical_key == summary_key
            )
        )
        if summary is None:
            summary = WikiPage(
                **scope,
                canonical_key=summary_key,
                title=document.file_name,
                normalized_name=fingerprint(document.file_name),
                page_type="summary",
            )
            session.add(summary)
            session.flush()
        else:
            summary.title = document.file_name
            summary.normalized_name = fingerprint(document.file_name)
        new_ids.add(summary.id)
        for candidate in candidates:
            page = _page_for_candidate(session, scope, candidate, document.id)
            if candidate.get("topic_ref"):
                topic_pages[candidate["topic_ref"]] = str(page.id)
            if selected := planned_ontology(candidate):
                current = ontology_by_page.get(page.id)
                if not current or (selected["correct_type"] and not current["correct_type"]):
                    ontology_by_page[page.id] = selected
                elif current["semantic_type"] == selected["semantic_type"]:
                    current["type_evidence"].extend(selected["type_evidence"])
            if page.id in new_ids:
                continue
            new_ids.add(page.id)
            topics.append(
                {
                    "topic_ref": f"T{len(topics) + 1}",
                    "page_id": str(page.id),
                    "title": page.title,
                    "kind": page.page_type,
                    "scope": page.topic_scope,
                }
            )
    old_ids = affected_page_ids(session, document.id)
    targets = old_ids | new_ids
    session.execute(
        delete(WikiDocumentPageTask).where(
            WikiDocumentPageTask.document_id == document.id,
            WikiDocumentPageTask.requested_version == state.requested_version,
        )
    )
    for page_id in sorted(targets, key=str):
        session.add(
            WikiDocumentPageTask(
                **scope,
                document_id=document.id,
                requested_version=state.requested_version,
                page_id=page_id,
                operation="upsert" if page_id in new_ids else "retract",
                planned_ontology=ontology_by_page.get(page_id),
            )
        )
    progress = {"candidate_count": len(topics), "planned_pages": len(targets),
                "identity_version": TOPIC_MAP_VERSION}
    if (state.map_progress or {}).get("explicit_page_rerun"):
        progress["explicit_page_rerun"] = True
    state.map_progress = progress
    state.plan_ready, state.input_hash = True, input_hash
    state.stage = "materials"
    append_log(document, f"Wiki page plan ready: pages={len(targets)}.")
    session.flush()
    return {**load_plan(session, state), "topic_pages": topic_pages}


def load_planning_context(session, delivery):
    knowledge, _ = lock_knowledge(session, delivery["kb_id"])
    document, state = lock_document(session, delivery["kb_id"], delivery["document_id"])
    require_round(document, state, delivery["requested_version"])
    return planning_context(session, knowledge.id)


def load_batch_context(session, kb_id):
    knowledge, _ = lock_knowledge(session, kb_id)
    parser_config = to_runtime(knowledge_configuration(knowledge))
    return {**planning_context(session, knowledge.id),
            "config_hash": generation_config_hash(knowledge.llm_id, parser_config)}


def planning_context(session, kb_id):
    pages = [{"page_id": str(row.id), "name": row.title, "kind": row.page_type,
              "canonical_key": row.canonical_key,
              "scope": row.topic_scope, "aliases": row.aliases,
              "description": row.summary, "status": row.status,
              "semantic_type": row.semantic_type, "type_evidence": row.type_evidence or [],
              "folder_id": str(row.folder_id) if row.folder_id else None}
             for row in session.execute(select(
                 WikiPage.id, WikiPage.title, WikiPage.page_type, WikiPage.topic_scope,
                 WikiPage.aliases, WikiPage.folder_id, WikiPage.summary, WikiPage.status,
                 WikiPage.canonical_key, WikiPage.semantic_type, WikiPageVersion.type_evidence,
             ).outerjoin(WikiPageVersion, (
                 (WikiPageVersion.kb_id == WikiPage.kb_id)
                 & (WikiPageVersion.wiki_page_id == WikiPage.id)
                 & (WikiPageVersion.page_version == WikiPage.version)
             )).where(WikiPage.kb_id == kb_id, WikiPage.page_type != "summary")
             .order_by(WikiPage.id))]
    folders = {folder.id: folder for folder in session.scalars(
        select(WikiFolder).where(WikiFolder.kb_id == kb_id).order_by(WikiFolder.id)
    )}
    paths, by_id = [], {}
    for folder in folders.values():
        parent = folders.get(folder.parent_id)
        path = [parent.name, folder.name] if parent else [folder.name]
        paths.append(path)
        by_id[str(folder.id)] = path
    for page in pages:
        page["folder_path"] = by_id.get(page["folder_id"], [])
    # 正文发布和状态推进不应使分类失效；只校验身份、目录归属及目录结构。
    revision = fingerprint({
        "pages": [{key: page[key] for key in (
            "page_id", "name", "kind", "scope", "aliases", "folder_id", "canonical_key",
            "semantic_type",
        )} for page in pages],
        "folders": [
            [str(folder.id), str(folder.parent_id), folder.name] for folder in folders.values()
        ],
    })
    return {"pages": pages, "folders": sorted(paths), "revision": revision}


def commit_map(
    session, delivery, *, config_hash, input_hash, materials, document_title, source_catalog=None,
):
    knowledge, scope = lock_knowledge(session, delivery["kb_id"])
    parser_config = to_runtime(knowledge_configuration(knowledge))
    document, state = lock_document(session, delivery["kb_id"], delivery["document_id"])
    require_round(document, state, delivery["requested_version"])
    if state.mapped_version == state.requested_version:
        return pending_page_ids(session, state)
    if document.file_name != document_title:
        raise WikiError("WIKI_SOURCE_CHANGED", retryable=False)
    if (
        not state.plan_ready
        or not state.source_ready
        or state.input_hash != input_hash
        or state.config_hash != config_hash
        or config_hash != generation_config_hash(knowledge.llm_id, parser_config)
    ):
        raise WikiDeferred("WIKI_INPUT_CHANGED")
    tasks = current_tasks(session, state)
    expected = {str(t.page_id) for t in tasks if t.operation == "upsert"}
    if {item["page_id"] for item in materials} != expected:
        raise WikiSuperseded("WIKI_MATERIAL_PLAN_MISMATCH", retryable=False)
    preserved = {as_uuid(item["page_id"]) for item in materials if item.get("preserve_existing")}
    if preserved:
        preserved = _settle_uncited_pages(
            session, document, state, tasks, preserved, source_catalog or {}
        )
    materials = [item for item in materials if not item.get("preserve_existing")]
    session.execute(delete(WikiPageSource).where(
        WikiPageSource.document_id == document.id, WikiPageSource.page_id.not_in(preserved)
    ))
    metadata_by_page = {item["page_id"]: item.get("source_context", {}).get("page_metadata", {})
                        for item in materials}
    for page in session.scalars(select(WikiPage).where(
        WikiPage.kb_id == knowledge.id,
        WikiPage.id.in_([as_uuid(item["page_id"]) for item in materials]),
    ).order_by(WikiPage.id).with_for_update()):
        metadata = metadata_by_page[str(page.id)]
        page.aliases = sorted(set([*page.aliases, *metadata.get("aliases", [])]))
        if page.folder_id is None and metadata.get("category_path"):
            page.folder_id = _folder(session, scope, metadata["category_path"])
    for item in materials:
        session.add(
            WikiPageSource(
                **scope,
                document_id=document.id,
                page_id=as_uuid(item["page_id"]),
                document_wiki_version=state.requested_version,
                content_hash=fingerprint(item),
                facts=item["facts"],
                chunk_refs=item["chunk_refs"],
                source_context=item["source_context"],
            )
        )
    dirty_pages(session, {t.page_id for t in tasks} - preserved)
    state.mapped_version = state.requested_version
    state.stage = "reducing"
    append_log(document, "Wiki Map committed; page generation pending.")
    session.flush()
    settle_progress(session, document, state)
    return pending_page_ids(session, state)


def _verified_previous_chunks(source, catalog):
    """只复用仍存在于当前文档的完整旧证据，保留旧引用句柄供 facts 使用。"""
    if not source.chunk_refs:
        return None
    by_id = {item["chunk_id"]: item for item in catalog.values()}
    verified = []
    for old in source.chunk_refs:
        current = by_id.get(old["chunk_id"])
        if current is None or (current["text"], current["heading"]) != (
            old["text"], old.get("heading", "")
        ):
            matches = [item for item in catalog.values()
                       if (item["text"], item["heading"]) == (old["text"], old.get("heading", ""))]
            if len(matches) != 1:
                return None
            current = matches[0]
        verified.append({**current, "ref": old["ref"]})
    return verified


def _settle_uncited_pages(session, document, state, tasks, page_ids, catalog):
    """引用降级保留经过当前原文验证的历史素材；已失效的旧证据仍走正常撤回。"""
    retained = set()
    skipped_count = 0
    by_page = {task.page_id: task for task in tasks}
    for page_id in sorted(page_ids, key=str):
        page = session.scalar(select(WikiPage).where(
            WikiPage.id == page_id, WikiPage.kb_id == document.kb_id
        ).with_for_update())
        if page is None or page.page_type == "summary":
            raise WikiError("WIKI_MATERIAL_PLAN_MISMATCH", retryable=False)
        source = session.scalar(select(WikiPageSource).where(
            WikiPageSource.document_id == document.id, WikiPageSource.page_id == page_id
        ))
        published = any(entry["document_id"] == str(document.id)
                        for entry in page.published_sources)
        if source is None and published:
            by_page[page_id].operation = "retract"
            continue
        if source is not None:
            verified = _verified_previous_chunks(source, catalog)
            if verified is None:
                by_page[page_id].operation = "retract"
                append_log(document,
                           f"Wiki 引用降级：主题 {page_id} 的旧证据已变化，按原流程撤回。")
                continue
            old_version, old_hash = source.document_wiki_version, source.content_hash
            already_published = any(
                (entry["document_id"], entry["version"], entry["content_hash"]) == (
                    str(document.id), old_version, old_hash
                ) for entry in page.published_sources
            )
            source.chunk_refs = verified
            source.document_wiki_version = state.requested_version
            source.content_hash = fingerprint({
                "page_id": str(page_id), "facts": source.facts, "chunk_refs": verified,
                "source_context": source.source_context,
            })
            page.published_sources = [
                {**entry, "version": source.document_wiki_version,
                 "content_hash": source.content_hash}
                if (entry["document_id"], entry["version"], entry["content_hash"]) == (
                    str(document.id), old_version, old_hash
                ) else entry
                for entry in page.published_sources
            ]
        retained.add(page_id)
        if source is not None and not already_published:
            # 上轮只提交了素材而未发布，必须真正 Reduce，不能将旧正文标成已完成。
            page.status = "updating"
            page.row_version += 1
            continue
        skipped_count += 1
        task = by_page[page_id]
        task.status, task.error_code, task.error_stage = (
            "skipped", "WIKI_TOPIC_WITHOUT_EVIDENCE", "citations"
        )
        session.flush()
        pending = session.scalar(select(WikiDocumentPageTask.subtask_id).where(
            WikiDocumentPageTask.page_id == page_id,
            WikiDocumentPageTask.status.not_in(TERMINAL_TASK_STATUSES),
        ).limit(1))
        if pending is None:
            page.status = "ready" if page.version > 0 else "unavailable"
            page.error_code = "WIKI_TOPIC_WITHOUT_EVIDENCE"
        page.row_version += 1
    append_log(document,
               f"Wiki 引用降级：跳过 {skipped_count} 个已计划主题，保留已验证的历史正文。")
    return retained


def pending_page_ids(session, state):
    return [
        str(t.page_id)
        for t in current_tasks(session, state)
        if t.status not in TERMINAL_TASK_STATUSES
    ]


def confirm_reused_map(session, delivery, input_hash, config_hash, *, document_title):
    knowledge, _ = lock_knowledge(session, delivery["kb_id"])
    parser_config = to_runtime(knowledge_configuration(knowledge))
    document, state = lock_document(session, delivery["kb_id"], delivery["document_id"])
    require_round(document, state, delivery["requested_version"])
    if state.mapped_version == state.requested_version:
        return pending_page_ids(session, state)
    if document.file_name != document_title:
        raise WikiDeferred("WIKI_SOURCE_CHANGED")
    if (
        state.input_hash != input_hash
        or state.config_hash != config_hash
        or config_hash != generation_config_hash(knowledge.llm_id, parser_config)
    ):
        raise WikiDeferred("WIKI_INPUT_CHANGED")
    state.plan_ready = True
    state.mapped_version = state.requested_version
    state.stage = "reducing"
    state.map_progress = {"reused": True, "identity_version": TOPIC_MAP_VERSION}
    append_log(document, "Wiki Map reused after source and configuration verification.")
    session.flush()
    settle_progress(session, document, state)
    return pending_page_ids(session, state)


def _publication_type(session, page, sources, participants):
    participating_ids = {item["document_id"] for item in participants}
    proposals = [
        source["source_context"].get("page_metadata", {}).get("_ontology")
        for source in sources if source["document_id"] in participating_ids
    ]
    proposed = [item for item in proposals if item and item.get("semantic_type")]
    correction = next((item for item in proposed if item["correct_type"]), None)
    choice = correction or (proposed[0] if proposed and page.semantic_type is None else None)
    kind = choice["kind"] if choice else page.page_type
    semantic_type = choice["semantic_type"] if choice else page.semantic_type
    ontology_version = choice["ontology_version"] if choice else page.ontology_version
    evidence = []
    if semantic_type:
        for source in sources:
            metadata = source["source_context"].get("page_metadata", {}).get("_ontology") or {}
            evidence.extend(
                {**item, "document_id": source["document_id"],
                 "document_version": source["version"]}
                for item in metadata.get("type_evidence", [])
                if item["semantic_type"] == semantic_type
            )
        if not evidence and page.version > 0 and page.semantic_type == semantic_type:
            evidence = session.scalar(
                select(WikiPageVersion.type_evidence).where(
                    WikiPageVersion.wiki_page_id == page.id,
                    WikiPageVersion.page_version == page.version,
                )
            ) or []
    return {
        "page_type": kind,
        "semantic_type": semantic_type,
        "ontology_version": ontology_version,
        "type_evidence": evidence,
    }


def load_reduce(session, kb_id, page_id, *, redelivered=False, failure_limit=None):
    knowledge, scope = lock_knowledge(session, kb_id)
    parser_config = to_runtime(knowledge_configuration(knowledge))
    page_id = as_uuid(page_id)
    sources = list(
        session.scalars(
            select(WikiPageSource)
            .where(
                WikiPageSource.kb_id == knowledge.id,
                WikiPageSource.page_id == page_id,
            )
            .order_by(WikiPageSource.document_id)
        )
    )
    tasks = list(
        session.scalars(
            select(WikiDocumentPageTask)
            .where(
                WikiDocumentPageTask.kb_id == knowledge.id,
                WikiDocumentPageTask.page_id == page_id,
                WikiDocumentPageTask.status.not_in(TERMINAL_TASK_STATUSES),
            )
            .order_by(WikiDocumentPageTask.document_id)
        )
    )
    ids = {s.document_id for s in sources} | {t.document_id for t in tasks}
    documents, states = lock_documents(session, kb_id, ids)
    page = session.scalar(
        select(WikiPage)
        .where(WikiPage.id == page_id, WikiPage.kb_id == knowledge.id)
        .with_for_update()
    )
    if page is None or (not tasks and page.status != "cleanup_pending"):
        return None
    config_hash = generation_config_hash(knowledge.llm_id, parser_config)
    participants = []
    for task in tasks:
        state = states[task.document_id]
        document = documents[task.document_id]
        if not state or task.requested_version != state.requested_version:
            task.status = "superseded"
            continue
        if state.status == "cancelled" or document.run == 2:
            task.status = "cancelled"
            continue
        if state.status == "failed":
            continue
        if not state.plan_ready or state.mapped_version != state.requested_version:
            # 其他文件尚未交付素材；它自己的 Map 完成后会重新唤醒本页。
            continue
        if state.operation == "upsert" and (document.status != 1 or not state.source_ready):
            continue
        participants.append(
            {
                "document_id": str(task.document_id),
                "requested_version": task.requested_version,
                "subtask_id": str(task.subtask_id),
            }
        )
    if not participants and page.status != "cleanup_pending":
        return None

    def load_failure(code):
        error = WikiError(code, retryable=False)
        error.wiki_snapshot = {"row_version": page.row_version, "participants": participants}
        return error

    if redelivered:
        page.failure_attempt += 1
        if failure_limit is not None and page.failure_attempt >= failure_limit:
            raise load_failure("WIKI_WORKER_LOSS_EXHAUSTED")
    for participant in participants:
        state = states[as_uuid(participant["document_id"])]
        if state.operation == "upsert" and state.config_hash != config_hash:
            raise load_failure("WIKI_CONFIG_CHANGED")

    published_materials = {
        (s["document_id"], s["content_hash"]) for s in page.published_sources
    }
    valid_sources = []
    summary_contexts = {row.document_id: row.source_context for row in session.execute(
        select(WikiPageSource.document_id, WikiPageSource.source_context)
        .join(WikiPage, WikiPage.id == WikiPageSource.page_id)
        .where(WikiPageSource.kb_id == knowledge.id, WikiPage.page_type == "summary",
               WikiPageSource.document_id.in_({source.document_id for source in sources}))
    )}
    for source in sources:
        document, state = documents[source.document_id], states[source.document_id]
        if (
            document.status != 1
            or state is None
            or not state.source_ready
            or state.mapped_version != state.requested_version
            or source.document_wiki_version != state.requested_version
        ):
            # 未交付当前素材的来源不参与本次生成，也不能使其他文件的任务失败。
            continue
        if (state.status == "cancelled" or document.run == 2) and (
            str(source.document_id), source.content_hash
        ) not in published_materials:
            # 取消任务不能借其他文件的 Reduce 发布尚未发布过的素材。
            continue
        valid_sources.append(
            {
                "document_id": str(document.id),
                "title": document.file_name,
                "version": source.document_wiki_version,
                "content_hash": source.content_hash,
                "facts": source.facts,
                "chunk_refs": source.chunk_refs,
                "source_context": {**source.source_context,
                                   "summary": summary_contexts.get(source.document_id, {}).get(
                                       "summary", source.source_context.get("summary", {}))},
            }
        )
    current_materials = {(s["document_id"], s["content_hash"]) for s in valid_sources}
    if not participants and not valid_sources and any(
        states[s.document_id] and states[s.document_id].status == "cancelled" for s in sources
    ):
        page.status, page.error_code = "failed", "WIKI_CANCELLED"
        page.row_version += 1
        return None
    if not participants and valid_sources:
        if page.version > 0 and current_materials == published_materials:
            # Cancellation may leave an unchanged, already published page fully supported.
            page.status, page.error_code = "ready", None
            page.row_version += 1
            page.defer_started_at = None
            page.published_sources = [
                {
                    "document_id": s["document_id"],
                    "version": s["version"],
                    "content_hash": s["content_hash"],
                }
                for s in valid_sources
            ]
            return None
        if all(states[as_uuid(s["document_id"])].status == "cancelled" for s in valid_sources):
            page.status, page.error_code = "failed", "WIKI_CANCELLED"
            page.row_version += 1
            return None
    page.row_version += 1
    links = [
        {"page_id": str(p.id), "title": p.title, "type": p.page_type}
        for p in session.scalars(
            select(WikiPage)
            .where(
                WikiPage.kb_id == knowledge.id,
                WikiPage.id != page_id,
                WikiPage.id.in_(
                    select(WikiPageSource.page_id).where(
                        WikiPageSource.document_id.in_(ids),
                        WikiPageSource.kb_id == knowledge.id,
                    )
                ),
                WikiPage.status.in_(["ready", "updating", "pending"]),
            )
            .order_by(WikiPage.id)
        )
    ]
    config = read_wiki_config(parser_config)
    return {
        **{k: str(v) for k, v in scope.items()},
        "page_id": str(page.id),
        "title": page.title,
        **_publication_type(session, page, valid_sources, participants),
        "aliases": page.aliases,
        "row_version": page.row_version,
        # 被排除的旧来源可能仍在旧正文中，不能把它作为本次模型输入带回。
        "content": page.content if published_materials <= current_materials else "",
        "llm_id": str(knowledge.llm_id),
        "language": config.language,
        "config_hash": generation_config_hash(knowledge.llm_id, parser_config),
        "sources": valid_sources,
        # 包含未参与生成的来源：其素材在生成期间增删或替换，也必须触发 CAS 冲突。
        "source_stamps": [
            {"document_id": str(s.document_id), "version": s.document_wiki_version,
             "content_hash": s.content_hash}
            for s in sources
        ],
        "participants": participants,
        "allowed_links": links,
    }


def commit_reduce(session, snapshot, result):
    kb_id, page_id = snapshot["kb_id"], as_uuid(snapshot["page_id"])
    knowledge, scope = lock_knowledge(session, kb_id)
    parser_config = to_runtime(knowledge_configuration(knowledge))
    ids = {p["document_id"] for p in snapshot["participants"]}
    source_stamps = snapshot.get("source_stamps", snapshot["sources"])
    ids.update(s["document_id"] for s in snapshot["sources"])
    locked_documents, locked_states = lock_documents(session, kb_id, ids)
    documents = {str(key): value for key, value in locked_documents.items()}
    states = {str(key): value for key, value in locked_states.items()}
    page = session.scalar(
        select(WikiPage)
        .where(WikiPage.id == page_id, WikiPage.kb_id == knowledge.id)
        .with_for_update()
    )
    if (
        page is None
        or page.row_version != snapshot["row_version"]
        or generation_config_hash(knowledge.llm_id, parser_config)
        != snapshot["config_hash"]
    ):
        raise WikiDeferred("WIKI_CAS_CONFLICT")
    actual = list(
        session.scalars(
            select(WikiPageSource).where(
                WikiPageSource.kb_id == knowledge.id, WikiPageSource.page_id == page.id
            )
        )
    )
    stamps = {(str(s.document_id), s.document_wiki_version, s.content_hash) for s in actual}
    if stamps != {(s["document_id"], s["version"], s["content_hash"]) for s in source_stamps}:
        raise WikiDeferred("WIKI_CAS_CONFLICT")
    for source in snapshot["sources"]:
        doc, state = documents[source["document_id"]], states[source["document_id"]]
        if (
            doc.status != 1
            or not state
            or not state.source_ready
            or state.requested_version != source["version"]
            or state.mapped_version != source["version"]
        ):
            raise WikiDeferred("WIKI_INPUT_CHANGED")
    for participant in snapshot["participants"]:
        doc, state = documents[participant["document_id"]], states[participant["document_id"]]
        if (
            not state
            or state.requested_version != participant["requested_version"]
            or state.status == "cancelled"
            or doc.run == 2
        ):
            raise WikiDeferred("WIKI_PARTICIPANT_CHANGED")
        task = session.get(WikiDocumentPageTask, as_uuid(participant["subtask_id"]))
        if not task or task.status in TERMINAL_TASK_STATUSES:
            raise WikiDeferred("WIKI_PARTICIPANT_CHANGED")
    has_sources = bool(snapshot["sources"])
    if not has_sources:
        result = {**result, "content": UNAVAILABLE_PAGE_CONTENT, "summary": "", "links": []}
    result["content"] = result["content"].replace("\r\n", "\n").replace("\r", "\n").strip()
    result["summary"] = result["summary"].strip()
    updated = session.execute(
        update(WikiPage)
        .where(WikiPage.id == page.id, WikiPage.row_version == snapshot["row_version"])
        .values(row_version=snapshot["row_version"] + 1)
        .execution_options(synchronize_session=False)
    )
    if updated.rowcount != 1:
        raise WikiDeferred("WIKI_CAS_CONFLICT")
    if has_sources and "semantic_type" in snapshot:
        page.page_type = snapshot["page_type"]
        page.semantic_type = snapshot["semantic_type"]
        page.ontology_version = snapshot["ontology_version"]
    content_hash = fingerprint(
        {
            "title": page.title.strip(),
            "content": result["content"].strip(),
            "summary": result["summary"].strip(),
            "page_type": page.page_type,
            **({"semantic_type": page.semantic_type} if page.semantic_type else {}),
            "aliases": sorted({normalize_name(alias) for alias in page.aliases}),
        }
    )
    previous_version = page.version
    changed = page.published_content_hash != content_hash
    page.content, page.summary = result["content"], result["summary"]
    availability_changed = has_sources != bool(page.published_sources)
    page.status = "ready" if has_sources else "unavailable"
    # 可用性按上次发布来源判断，不能使用已被调度改成 pending/updating 的状态。
    if (has_sources and page.version == 0) or (
        page.version > 0 and (changed or availability_changed)
    ):
        page.version += 1
    page.published_content_hash = content_hash
    page.row_version = snapshot["row_version"] + 1
    page.failure_attempt, page.defer_count, page.error_code = 0, 0, None
    page.defer_started_at = None
    page.published_sources = [
        {
            "document_id": s["document_id"],
            "version": s["version"],
            "content_hash": s["content_hash"],
        }
        for s in snapshot["sources"]
    ]
    if page.version != previous_version:
        from ..wiki_faq.jobs import record_publication

        record_publication(session, scope, page, previous_version, snapshot)
    session.execute(delete(WikiPageLink).where(WikiPageLink.source_page_id == page.id))
    for target in sorted(set(result["links"])):
        session.add(WikiPageLink(**scope, source_page_id=page.id, target_page_id=as_uuid(target)))
    for participant in snapshot["participants"]:
        task = session.get(WikiDocumentPageTask, as_uuid(participant["subtask_id"]))
        task.status, task.error_code = "succeeded", None
    session.flush()
    for doc_id in sorted({p["document_id"] for p in snapshot["participants"]}):
        settle_progress(session, documents[doc_id], states[doc_id])
    return {"page_id": str(page.id), "version": page.version, "status": page.status}
