"""Reuse known page identities and plan one coherent directory before persistence."""

import logging
from collections import defaultdict
from difflib import SequenceMatcher

from .batching import batches, optional_items
from .config import TAXONOMY_TYPE_LABELS, WikiError, normalize_name
from .contracts import FolderAssignments, IdentityMatches
from .identity import normalize_topic_name, same_name_target, topic_names
from .model import request_tokens, tokens
from .resolution import resolve_against_pages

logger = logging.getLogger(__name__)

IDENTITY_CANDIDATE_LIMIT = 5
IDENTITY_SIMILARITY_THRESHOLD = 0.5


def _similarity_names(topic):
    # 只放宽精确身份匹配，模糊候选仍用原词界和阈值，避免扩大模型判断范围。
    return {normalize_name(topic.get("name") or topic.get("title", "")),
            *(normalize_name(alias) for alias in topic.get("aliases", []))}


def _planning_items(model, stage, data, schema, field):
    """可选的匹配和导航决策缺失时沿用确定性结果，调用故障仍上抛。"""
    try:
        return model.call(stage, data, schema, repair_attempts=0)[field]
    except WikiError as exc:
        if exc.code not in {"WIKI_MODEL_OUTPUT_INVALID", "WIKI_MODEL_OUTPUT_TRUNCATED"}:
            raise
        logger.warning("Wiki 规划输出不可用 stage=%s reason=%s", stage, exc.code)
        return []


def reconcile(model, snapshot, topics, context, *, defer_legacy_reuse=False):
    pages = context["pages"]
    cases, shortlists = [], {}
    for topic in topics:
        if topic.get("semantic_type") and resolve_against_pages(model, snapshot, topic, pages):
            continue
        compatible = [
            page for page in pages
            if not page.get("semantic_type") or not topic.get("semantic_type")
            or page["semantic_type"] == topic["semantic_type"]
        ]
        target = same_name_target(
            topic, compatible, kb_id=snapshot["kb_id"], document_id=snapshot["document_id"],
        )
        if target is not None:
            topic["existing_page_id"] = target["page_id"]
            continue
        names = topic_names(topic)
        available = [p for p in compatible if p["kind"] == topic["kind"]]
        exact = [p for p in available if names & topic_names(p)
                 and normalize_name(p["scope"]) == normalize_name(topic["scope"])]
        if len(exact) == 1:
            topic["existing_page_id"] = exact[0]["page_id"]
            continue
        scored = []
        names = _similarity_names(topic)
        for page in available:
            old_names = _similarity_names(page)
            score = max(SequenceMatcher(None, name, old).ratio()
                        for name in names for old in old_names)
            if score >= IDENTITY_SIMILARITY_THRESHOLD:
                scored.append((score, page))
        selected = [p for _, p in sorted(scored, key=lambda pair: -pair[0])[
            :IDENTITY_CANDIDATE_LIMIT
        ]]
        if not selected:
            continue
        choices = {f"E{index + 1}": page for index, page in enumerate(selected)}
        shortlists[topic["topic_ref"]] = choices
        cases.append({"candidate_ref": topic["topic_ref"], "name": topic["name"],
                      "kind": topic["kind"], "aliases": topic["aliases"], "scope": topic["scope"],
                      "candidates": [{"page_ref": ref, "title": p["name"],
                                      "aliases": p["aliases"], "scope": p["scope"]}
                                     for ref, p in choices.items()]})
    by_ref = {topic["topic_ref"]: topic for topic in topics}
    def build(values):
        return {"language": snapshot["language"], "items": values}
    for group in batches(cases, stage="wiki_identity_v2", build=build,
                         schema=IdentityMatches, settings=model.settings) if cases else []:
        refs = {case["candidate_ref"] for case in group}

        matches = _planning_items(model, "wiki_identity_v2", build(group), IdentityMatches,
                                  "matches")
        decisions = defaultdict(set)
        for match in matches:
            ref = match["candidate_ref"]
            if ref in refs:
                decisions[ref].add(match["page_ref"])
        for ref, targets in decisions.items():
            # 同一候选的重复决定必须一致，冲突或越界时不采用模型合并。
            if len(targets) > 1:
                logger.warning("Wiki 已忽略冲突的页面匹配 candidate_ref=%s", ref)
                continue
            target = next(iter(targets))
            if target is None:
                continue
            if target not in shortlists[ref]:
                logger.warning("Wiki 已忽略越界的页面匹配 candidate_ref=%s", ref)
                continue
            by_ref[ref]["existing_page_id"] = shortlists[ref][target]["page_id"]
    if not defer_legacy_reuse:
        reuse_qualified_legacy_pages(topics, pages)
    return topics


def reuse_qualified_legacy_pages(topics, pages):
    """限定标题只区分同名候选，仍可用明确别名和归属认领唯一的未分类旧页。"""
    pending = [t for t in topics if t.get("disambiguated") and not t.get("existing_page_id")]
    if not pending:
        return
    occupied = {t["existing_page_id"] for t in topics if t.get("existing_page_id")}
    legacy_titles = defaultdict(list)
    by_identity = defaultdict(set)
    for page in pages:
        if page.get("semantic_type"):
            continue
        legacy_titles[page["kind"], normalize_topic_name(page["name"])].append(page["page_id"])
        scope = normalize_name(page["scope"])
        if not scope:
            continue
        for name in topic_names(page):
            by_identity[page["kind"], scope, name].add(page["page_id"])

    # 原标题精确命中旧页时优先绑定，防止另一个已区分的候选靠共用别名抢占同页。
    title_claims = defaultdict(list)
    for topic in pending:
        if "original_name" not in topic:
            matches = legacy_titles[topic["kind"], normalize_topic_name(topic["name"])]
            if len(matches) == 1:
                title_claims[matches[0]].append(topic)
    for page_id, topics_for_title in title_claims.items():
        if len(topics_for_title) == 1 and page_id not in occupied:
            topics_for_title[0]["existing_page_id"] = page_id
            occupied.add(page_id)

    claims = defaultdict(list)
    for topic in pending:
        if topic.get("existing_page_id"):
            continue
        scope = normalize_name(topic["scope"])
        matches = set()
        for name in topic_names(topic):
            matches.update(by_identity.get((topic["kind"], scope, name), ()))
        for page_id in matches:
            claims[page_id].append((topic, len(matches)))
    # 双向唯一：同一个未分类旧页不能同时被已判为不同对象的两个候选认领。
    for page_id, candidates in claims.items():
        if len(candidates) == 1 and page_id not in occupied:
            topic, match_count = candidates[0]
            if match_count == 1:
                topic["existing_page_id"] = page_id


TAXONOMY_DESCRIPTION_CHARS = 400
TAXONOMY_CONTEXT_MARGIN_TOKENS = 128


def _taxonomy_subject(topic):
    return {
        "name": topic.get("name") or topic.get("title"), "kind": topic["kind"],
        "scope": topic.get("scope", ""), "aliases": topic.get("aliases", []),
        "description": topic.get("description", "")[:TAXONOMY_DESCRIPTION_CHARS],
        **({"semantic_type": semantic_type}
           if (semantic_type := topic.get("semantic_type")) else {}),
    }


def validate_category_path(path):
    for index, name in enumerate(path):
        if (not name.strip() or len(name) > 200 or "/" in name or "\n" in name
                or "\r" in name or normalize_name(name) in TAXONOMY_TYPE_LABELS):
            raise ValueError(
                f"Invalid navigation category at category_path[{index}]: {name!r}. "
                "Each level must be nonblank, at most 200 characters, without '/', CR or LF; "
                f"forbidden labels after normalization: {sorted(TAXONOMY_TYPE_LABELS)}. "
                "Choose a subject-based category, not an entity/concept type label."
            )


def taxonomy(model, snapshot, topics, context):
    known = {page["page_id"]: page for page in context["pages"]}
    pending = [topic for topic in topics
               if not known.get(topic.get("existing_page_id"), {}).get("folder_id")]
    if not pending:
        return topics
    by_ref = {topic["topic_ref"]: topic for topic in pending}
    items = [{"topic_ref": topic["topic_ref"], **_taxonomy_subject(topic)} for topic in pending]
    pending_ids = {topic.get("existing_page_id") for topic in pending}
    references = [
        {**_taxonomy_subject(page), "category_path": page.get("folder_path", [])}
        for page in context["pages"]
        if page["page_id"] not in pending_ids
        and page.get("status") not in {"failed", "unavailable"}
    ]
    peers = [_taxonomy_subject(topic) for topic in topics]
    paths = sorted(context["folders"], key=lambda path: (len(path), path))
    base = {"language": snapshot["language"], "topics": [], "existing_paths": [],
            "reference_topics": [], "peer_topics": []}
    remaining = items
    while remaining:
        # 先为一个完整待分类对象留出预算，参考目录和兄弟主题只能占用剩余空间。
        largest = max(remaining, key=tokens)
        available = model.settings.kb_wiki_input_tokens - request_tokens(
            "wiki_taxonomy_v2", {**base, "topics": [largest]}, FolderAssignments
        ) - TAXONOMY_CONTEXT_MARGIN_TOKENS
        budget = max(0, min(model.settings.kb_wiki_input_tokens // 2, available)) // 3
        navigation = {
            "existing_paths": optional_items(paths, budget),
            "reference_topics": optional_items(references, budget),
            "peer_topics": optional_items(peers, budget),
        }

        def build(values, navigation=navigation):
            return {**base, **navigation, "topics": values}

        # 每批结束后重新计算上下文，后批必须能参考前批已确认的分类。
        group = next(batches(remaining, stage="wiki_taxonomy_v2", build=build,
                             schema=FolderAssignments, settings=model.settings))
        refs = {item["topic_ref"] for item in group}

        assignments = _planning_items(model, "wiki_taxonomy_v2", build(group),
                                      FolderAssignments, "assignments")
        selected = {}
        for assignment in assignments:
            ref = assignment["topic_ref"]
            if ref in refs:
                selected.setdefault(ref, assignment["category_path"])
        if len(selected) < len(refs):
            logger.warning("Wiki 目录缺少有效分类 fallback_count=%s", len(refs) - len(selected))
        for item in group:
            topic = by_ref[item["topic_ref"]]
            # 新主题回退根目录。显式重规划预览保留未能分类的旧目录。
            path = selected.get(item["topic_ref"], topic.get("previous_path", []))
            topic["category_path"] = path
            # 优先保留本轮前批的决定，不能被大量历史参考挤出预算。
            references.insert(0, {**_taxonomy_subject(topic), "category_path": path})
            if path and path not in paths:
                paths.append(path)
        paths.sort(key=lambda path: (len(path), path))
        remaining = remaining[len(group):]
    return topics
