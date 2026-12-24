"""Wiki 主题身份不依赖模型自由填写的 scope。"""

import re
from typing import Any

from .config import WikiError, fingerprint, normalize_name, source_reference_key

TOPIC_IDENTITY_VERSION = "wiki_topic_identity_v3"
TOPIC_MAP_VERSION = "wiki_ontology_v2"

# 紧邻汉字的英文或型号必须包含字母。保留英文词界、纯数字和规格之间的空格。
_HAN = r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002ebef\U00030000-\U000323af]"
_MIXED_SPACE = re.compile(rf"(?<={_HAN}) (?=[0-9]*[a-z])|([a-z][0-9]*) (?={_HAN})")


def normalize_topic_name(value: str) -> str:
    """仅用于 Wiki 主题和别名匹配，保留原始标题、目录与范围。"""
    name = normalize_name(value)
    if " " not in name or name.isascii():
        return name
    return _MIXED_SPACE.sub(r"\1", name)


def topic_names(topic: dict) -> set[str]:
    title = topic.get("name") or topic.get("title", "")
    return {normalize_topic_name(s) for s in [title, *topic.get("aliases", [])] if s.strip()}


def topic_identity(kind: str, name: str) -> tuple[str, str]:
    return kind, normalize_topic_name(name)


def merge_candidate(target: dict[str, Any], incoming: dict[str, Any]) -> None:
    target["source_refs"] = sorted(
        set(target["source_refs"]) | set(incoming["source_refs"]), key=source_reference_key,
    )
    if incoming.get("type_evidence"):
        evidence = {
            (item["source_ref"], item["quote"]): item
            for item in [*target.get("type_evidence", []), *incoming["type_evidence"]]
        }
        target["type_evidence"] = list(evidence.values())
    target["aliases"] = sorted(
        (set(target["aliases"]) | set(incoming["aliases"]) | {incoming["name"]})
        - {target["name"]},
    )


def same_name_target(
    candidate: dict[str, Any], pages: list[dict[str, Any]], *, kb_id: str, document_id: str,
) -> dict[str, Any] | None:
    identity = topic_identity(candidate["kind"], candidate["name"])
    matches = [page for page in pages if topic_identity(page["kind"], page["name"]) == identity]
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    # 历史重复页只沿用已明确的归属，不让模型从同名候选中任意选页。
    explicit = [page for page in matches if page["page_id"] == candidate.get("existing_page_id")]
    if explicit:
        return explicit[0]
    old_key = fingerprint([
        candidate["kind"], normalize_name(candidate["name"]),
        normalize_name(candidate["scope"]) or str(document_id),
    ])
    legacy = [page for page in matches if page.get("canonical_key") == old_key]
    if len(legacy) == 1:
        return legacy[0]
    # 旧版可能为两种排版各建了一页。精确写法唯一时沿用原页，不批量改写历史归属。
    original = normalize_name(candidate["name"])
    exact = [page for page in matches if normalize_name(page["name"]) == original]
    if len(exact) == 1:
        return exact[0]
    raise WikiError("WIKI_IDENTITY_AMBIGUOUS", retryable=False, diagnostics={
        "stage": "wiki_identity_v2", "knowledge_id": str(kb_id),
        "document_id": str(document_id), "kind": identity[0], "identity_name": identity[1],
        "page_ids": sorted(page["page_id"] for page in matches),
        "error_message": "同名同类型主题对应多个历史页面，无法唯一确定归属，需要定向处理重复页",
    })
