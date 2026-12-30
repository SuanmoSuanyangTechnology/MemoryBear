"""Evidence-bounded Map extraction, compression and page rendering."""

from __future__ import annotations

import logging
import re
from collections import defaultdict

from ...tasks.observability import current_parent_task_id
from ..chunk.token_utils import split_by_token_limit
from .batching import optional_items, parallel
from .config import WikiError, fingerprint, source_reference_key
from .contracts import Candidates, Compacted, EvidencePage
from .diagnostics import diagnostic_json
from .identity import merge_candidate, topic_identity
from .model import request_tokens, tokens
from .ontology import TYPES, candidate_identity, with_verified_type

logger = logging.getLogger(__name__)

CITATION = re.compile(r"\[\^([A-Za-z0-9_-]+)\]")
VISIBLE_SOURCE_MARKER = re.compile(rf"{CITATION.pattern}|\[\[[SR][0-9]+\]\]")
CITATION_DEFINITION = re.compile(
    r"^ {0,3}\[\^([A-Za-z0-9_-]+)\]:[^\n]*(?:\n(?: {4}|\t)[^\n]*)*(?:\n|$)", re.M
)
PAGE_LINK = re.compile(r"\[\[([^\]|]+)\|([^\]\n]+)\]\]")
HTML_LINE_BREAK = re.compile(r"(?:<br[ \t]*(?:/[ \t]*)?>[ \t]*)+", re.I)
EXECUTABLE_LINK = re.compile(r"\]\(\s*(?:javascript|vbscript|data):", re.I)
# 补链只处理正文，避免把现有链接、图片地址或 HTML 属性中的同名主题改成 Wiki 链接。
EXISTING_MARKUP = re.compile(
    r"\[\[.*?\]\]|\[\^[^\]]+\]"
    r"|!?\[(?:\\.|[^\]\\\n])*\]\((?:\\.|[^()\\\n]|\([^()\n]*\))*\)"
    r"|(?is:<a\b[^>]*>.*?</a\s*>)|<[^>\n]+>"
)
CODE_ISLANDS = re.compile(
    r"^ {0,3}(?P<backticks>`{3,})[^`\n]*\n.*?^ {0,3}(?P=backticks)`*[ \t]*$"
    r"|^ {0,3}(?P<tildes>~{3,})[^\n]*\n.*?^ {0,3}(?P=tildes)~*[ \t]*$"
    r"|(?<!`)(?P<inline>`+)(?!`)[^\n]*?(?<!`)(?P=inline)(?!`)",
    re.M | re.S,
)
INDENTED_CODE = re.compile(r"^(?: {4}|\t)[^\n]*", re.M)


def markdown_parts(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    offset = 0
    for match in CODE_ISLANDS.finditer(text):
        yield False, text[offset : match.start()]
        yield True, match[0]
        offset = match.end()
    yield False, text[offset:]


def rewrite_markdown_text(text, transform):
    return "".join(part if code else transform(part) for code, part in markdown_parts(text))


def require_refs(actual, allowed, *, complete=False):
    actual, allowed = set(actual), set(allowed)
    if not actual.issubset(allowed) or (complete and actual != allowed):
        raise ValueError(
            "Unknown or missing evidence handles: "
            f"unknown={sorted(actual - allowed)}, "
            f"missing={sorted(allowed - actual) if complete else []}"
        )


def normalize_markdown_breaks(text: str) -> str:
    # 现有 Wiki 阅读器过滤 HTML，表格单元格用可见的分隔符保留各项内容。
    return rewrite_markdown_text(text, lambda part: HTML_LINE_BREAK.sub(" / ", part))


def validate_markdown(text, source_refs, links) -> str:
    if HTML_LINE_BREAK.fullmatch(text.strip()):
        raise ValueError("Wiki content must not consist only of line breaks")
    # 无法绑定的内链仅保留显示文字，代码示例原样保留。
    normalized = rewrite_markdown_text(
        normalize_markdown_breaks(text),
        lambda part: PAGE_LINK.sub(
            lambda match: match[0] if match[1] in links else match[2], part
        ),
    )
    text = "".join(part for code, part in markdown_parts(normalized) if not code)
    if EXECUTABLE_LINK.search(text):
        raise ValueError("Executable Markdown links are not allowed")
    cited = set(CITATION.findall(text))
    # Structured source_refs owns coverage; visible footnotes are optional legacy input.
    require_refs(cited, source_refs)
    return readable_markdown(normalized, source_refs)


def readable_markdown(text, source_refs):
    """Hide evidence markers without changing prose, Wiki links or code examples."""
    allowed = set(source_refs)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    code_spans = [match.span() for match in CODE_ISLANDS.finditer(text)]

    def remove_definition(match):
        in_code = any(start <= match.start() < end for start, end in code_spans)
        return "" if match[1] in allowed and not in_code else match[0]

    # Remove whole definitions, including any inline code within their source descriptions.
    text = CITATION_DEFINITION.sub(remove_definition, text)

    code_spans = [match.span() for pattern in (CODE_ISLANDS, INDENTED_CODE)
                  for match in pattern.finditer(text)]

    def remove_marker(match):
        if any(start <= match.start() < end for start, end in code_spans):
            return match[0]
        # S/R 数字编号为来源标记；S 在读取时可能已重映射为 R，不能仅按当前目录匹配。
        # 真正的 Wiki 页面引用含有 |，不属于此匹配；未知自定义脚注仍原样保留。
        return "" if match[1] is None or match[1] in allowed else match[0]

    return VISIBLE_SOURCE_MARKER.sub(remove_marker, text)


def model_sources(sources):
    return [{key: item[key] for key in ("ref", "heading", "text")} for item in sources]


def model_topics(topics):
    return [
        {**{key: item[key] for key in ("topic_ref", "kind", "title", "scope")},
         "aliases": item.get("aliases", [])}
        for item in topics
    ]


# 每个原始分段最多拆两层，串行处理子批次，不扩大线程池并发。
_CANDIDATE_SPLIT_DEPTH = 2


def _split_candidate_sources(segment: list[dict]) -> tuple[list[dict], list[dict]] | None:
    if len(segment) > 1:
        middle = len(segment) // 2
        return segment[:middle], segment[middle:]
    if not segment:
        return None
    # 单个长来源仍可能生成过多主题。优先在中部句末断开，保留原引用与全部正文。
    source = segment[0]
    text = source["text"]
    middle = len(text) // 2
    boundaries = (m.end() for m in re.finditer(r"[\n。！？.!?]", text)
                  if len(text) // 3 <= m.end() <= 2 * len(text) // 3)
    cut = min(boundaries, key=lambda i: abs(i - middle), default=middle)
    if not text[:cut].strip() or not text[cut:].strip():
        return None
    return [{**source, "text": text[:cut]}], [{**source, "text": text[cut:]}]


def extract_candidates(model, snapshot, segments):
    def extract_batch(segment):
        source_text = {s["ref"]: s["text"] for s in segment}

        def validate(value):
            verified = []
            first_error = None
            for candidate in value["candidates"]:
                try:
                    require_refs(candidate["source_refs"], source_text)
                    verified.append(with_verified_type(candidate, source_text))
                except ValueError as exc:
                    first_error = first_error or exc
            if first_error is not None:
                if not verified:
                    raise first_error
                logger.warning(
                    "Wiki 分段已跳过证据校验失败的候选 task_id=%s document_id=%s skipped=%s",
                    current_parent_task_id(), snapshot.get("document_id"),
                    len(value["candidates"]) - len(verified),
                )
            value["candidates"] = verified

        result = model.call(
            "wiki_candidates_v1",
            {
                "language": snapshot["language"],
                "document_title": snapshot["title"],
                "extraction_focus": snapshot["extract_prompt"],
                "sources": model_sources(segment),
            },
            Candidates,
            validate,
        )
        return result

    def extract(segment, depth=0):
        try:
            return extract_batch(segment)
        except WikiError as exc:
            if exc.code != "WIKI_MODEL_OUTPUT_TRUNCATED":
                raise
            parts = _split_candidate_sources(segment) if depth < _CANDIDATE_SPLIT_DEPTH else None
            if not parts:
                raise WikiError(exc.code, retryable=False, diagnostics=exc.diagnostics) from exc
            logger.warning(
                "Wiki 候选输出截断，拆分后重新提取 document_id=%s sources=%s depth=%s",
                snapshot.get("document_id"), len(segment), depth + 1,
            )
        # 子批次各自校验证据。任一失败都不能将部分结果当作完整分段交付。
        return {"candidates": [
            item for part in parts for item in extract(part, depth + 1)["candidates"]
        ]}

    results = parallel([lambda segment=segment: extract(segment) for segment in segments],
                       model.settings)
    candidates = {}
    for segment_index, result in enumerate(results, start=1):
        for item in result["candidates"]:
            key = topic_identity(candidate_identity(item), item["name"])
            if key in candidates:
                logger.info("Wiki 分段主题归并 %s", diagnostic_json({
                    "stage": "wiki_candidates_v1", "task_id": current_parent_task_id(),
                    "knowledge_id": snapshot.get("kb_id"),
                    "document_id": snapshot.get("document_id"), "identity": key,
                    "scopes": [candidates[key]["scope"], item["scope"]],
                }))
                merge_candidate(candidates[key], item)
            else:
                candidates[key] = item
        logger.info(
            "Wiki candidate accumulation document_id=%s segment=%s/%s "
            "segment_candidates=%s unique_candidates=%s named_candidates=%s topic_limit=%s",
            snapshot.get("document_id"),
            segment_index,
            len(segments),
            len(result["candidates"]),
            len(candidates),
            len(candidates),
            model.settings.kb_wiki_max_topics,
        )
    return list(candidates.values())


def compress(model, items, *, target, language, limit=None):
    """Bounded recursive compaction with traceable identities for retained evidence."""
    limit = limit or model.settings.kb_wiki_input_tokens // 3
    if tokens(items) <= limit:
        return items
    limit = min(limit, model.settings.kb_wiki_input_tokens - request_tokens(
        "wiki_evidence_compact_v1",
        {"language": language, "target": target, "budget": 128, "items": []}, Compacted
    ) - 256)
    if limit < 128:
        raise WikiError("WIKI_CONTEXT_BUDGET_EXCEEDED", retryable=False)
    expanded, identities = [], {}
    for index, item in enumerate(items):
        if tokens(item) <= limit:
            expanded.append(item)
            continue
        available = limit - tokens({**item, "text": ""}) - 64
        if available < 1:
            raise WikiError("WIKI_EVIDENCE_ITEM_TOO_LARGE", retryable=False)
        for part_index, text in enumerate(split_by_token_limit(
            item["text"], available, disallowed_special=()
        )):
            ref = f"PART_{index}_{part_index}"
            identities[ref] = item["source_item_refs"]
            expanded.append({**item, "text": text, "source_item_refs": [ref]})
    items = expanded

    def restore(values):
        return [{**item, "source_item_refs": sorted({
            original for ref in item["source_item_refs"] for original in identities.get(ref, [ref])
        })} for item in values]

    def compaction_input(values):
        return {"language": language, "target": target, "budget": max(128, limit // 2),
                "items": [{**item, "source_item_refs": [f"I{i + 1}"]}
                          for i, item in enumerate(values)]}

    for _ in range(model.settings.kb_wiki_compact_depth):
        if tokens(items) <= limit:
            return restore(items)
        groups, group = [], []
        for item in items:
            if tokens(item) > limit:
                raise WikiError("WIKI_EVIDENCE_ITEM_TOO_LARGE", retryable=False)
            if group and (tokens([*group, item]) > limit or request_tokens(
                "wiki_evidence_compact_v1", compaction_input([*group, item]), Compacted
            ) > model.settings.kb_wiki_input_tokens):
                groups.append(group)
                group = []
            group.append(item)
        if group:
            groups.append(group)
        compressed = []
        for group in groups:
            # 模型只处理本批次身份；原始身份留在边界内，避免与来源句柄混用。
            originals = {f"I{i + 1}": item for i, item in enumerate(group)}

            def validate(value, originals=originals):
                require_refs(
                    value["covered_item_refs"] + value["omitted_item_refs"],
                    originals,
                )
                if not value["items"]:
                    raise ValueError("Compaction returned no usable evidence items")
                retained, missing_sources = set(), set()
                for item in value["items"]:
                    if not item["text"].strip():
                        raise ValueError("Compaction returned blank evidence text")
                    require_refs(item["source_item_refs"], originals)
                    support = {
                        ref
                        for item_ref in item["source_item_refs"]
                        for ref in originals[item_ref]["source_refs"]
                    }
                    require_refs(item["source_refs"], support)
                    retained.update(item["source_item_refs"])
                    missing_sources.update(support - set(item["source_refs"]))
                    # 来源由保留条目的原始映射回填，不依赖模型完整抄写。
                    item["source_refs"] = sorted(support)
                omitted = sorted(originals.keys() - retained)
                if omitted or value["omitted_item_refs"] or missing_sources:
                    from ...tasks.observability import current_parent_task_id

                    logger.warning("Wiki 证据压缩部分覆盖 %s", diagnostic_json({
                        "event": "wiki_compaction_partial_coverage",
                        "stage": "wiki_evidence_compact_v1",
                        "task_id": current_parent_task_id(), "model_id": model.model_id,
                        "input_items": len(originals), "retained_items": len(retained),
                        "omitted_item_refs": omitted,
                        "reported_omitted_item_refs": value["omitted_item_refs"],
                        "restored_source_refs": sorted(missing_sources),
                    }))

            result = model.call(
                "wiki_evidence_compact_v1",
                compaction_input(group),
                Compacted,
                validate,
            )
            compressed.extend({**item, "source_item_refs": sorted({
                original
                for item_ref in item["source_item_refs"]
                for original in originals[item_ref]["source_item_refs"]
            })} for item in result["items"])
        items = compressed
    if tokens(items) > limit:
        raise WikiError("WIKI_COMPACTION_BUDGET_EXCEEDED", retryable=False)
    return restore(items)


def reduce_input(snapshot):
    catalog, evidence, source_mapping = [], [], {}
    for source in snapshot["sources"]:
        mapping = {}
        original_order = source.get("source_context", {}).get("format") == "original_evidence_v2"
        for chunk in sorted(source["chunk_refs"], key=lambda c: (
            source_reference_key(c["ref"]) if original_order else c["ref"]
        )):
            ref = f"R{len(catalog) + 1}"
            mapping[chunk["ref"]] = ref
            catalog.append(
                {
                    "ref": ref,
                    "document_id": source["document_id"],
                    "document_title": source["title"],
                    "chunk_id": chunk["chunk_id"],
                    "quote": chunk["text"],
                }
            )
        source_mapping[source["document_id"]] = mapping
        for index, fact in enumerate(source["facts"]):
            fact_ref = "F" + fingerprint([source["document_id"], source["version"], index])[:20]
            evidence.append(
                {
                    "source_item_refs": [fact_ref],
                    "text": fact["text"],
                    "qualifiers": fact["qualifiers"],
                    "source_refs": [mapping[ref] for ref in fact["source_refs"]],
                }
            )
    return catalog, evidence, source_mapping


def render_links(text, mapping):
    links = []

    def substitute(match):
        if match[1] not in mapping:
            return match[2]
        target = mapping[match[1]]
        links.append(target)
        return f"[[{target}|{match[2]}]]"

    return rewrite_markdown_text(text, lambda part: PAGE_LINK.sub(substitute, part)), links


def link_mentions(text, choices):
    """Link unambiguous literal mentions, preserving code and existing links/citations."""
    names = defaultdict(set)
    for choice in choices:
        for label in [choice["title"], *choice.get("aliases", [])]:
            if len(label) >= 2 and not any(char in label for char in "[]|\n"):
                names[label].add(choice["page_id"])
    names = {name: next(iter(targets)) for name, targets in names.items() if len(targets) == 1}
    if not names:
        return text, []
    pattern = re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(
        re.escape(name) for name in sorted(names, key=lambda name: -len(name))
    ) + r")(?![A-Za-z0-9_])")
    targets = []

    def transform(part):
        offset, result = 0, []

        def replace(match):
            target = names[match[0]]
            targets.append(target)
            return f"[[{target}|{match[0]}]]"

        for match in EXISTING_MARKUP.finditer(part):
            result.extend([pattern.sub(replace, part[offset:match.start()]), match[0]])
            offset = match.end()
        result.append(pattern.sub(replace, part[offset:]))
        return "".join(result)

    return rewrite_markdown_text(text, transform), targets


def generate_page(model, snapshot):
    if not snapshot["sources"]:
        return {"content": "", "summary": "", "links": []}
    catalog, _, _ = reduce_input(snapshot)
    if snapshot["page_type"] == "summary":
        source = snapshot["sources"][0]
        summary = source["source_context"]["summary"]
        topics = {t["topic_ref"]: t["page_id"] for t in source["source_context"]["topics"]}
        require_refs(
            summary["source_refs"], [c["ref"] for c in source["chunk_refs"]], complete=True
        )
        markdown = validate_markdown(
            summary["summary_markdown"], summary["source_refs"], topics
        )
        text, links = render_links(markdown, topics)
        return {"content": text, "summary": summary["summary_line"], "links": links}
    items = [{"source_item_refs": [c["ref"]], "text": c["quote"], "qualifiers": [],
              "source_refs": [c["ref"]]} for c in catalog]
    selected_links = optional_items(snapshot["allowed_links"],
                                    model.settings.kb_wiki_input_tokens // 8)
    links = {f"L{i + 1}": p["page_id"] for i, p in enumerate(selected_links)}
    allowed_refs = {item["ref"] for item in catalog}

    def validate(value):
        from ...tasks.observability import current_parent_task_id

        # 页面引用只需指向实际采用的合法证据，不要求模型枚举全部输入编号。
        unknown = sorted(set(value["source_refs"]) - allowed_refs)
        value["source_refs"] = list(dict.fromkeys(
            ref for ref in value["source_refs"] if ref in allowed_refs
        ))
        if unknown:
            logger.warning("Wiki 页面引用降级 %s", diagnostic_json({
                "event": "wiki_page_source_refs_filtered", "stage": "wiki_page_original_v2",
                "task_id": current_parent_task_id(), "knowledge_id": snapshot.get("kb_id"),
                "page_id": snapshot.get("page_id"), "model_id": model.model_id,
                "unknown_sources": unknown, "valid_sources": len(value["source_refs"]),
                "input_sources": len(allowed_refs),
            }))
        if not value["source_refs"]:
            raise ValueError("Wiki page has no valid evidence handles after filtering")
        value["content_markdown"] = validate_markdown(
            value["content_markdown"], value["source_refs"], links
        )
        if not value["content_markdown"].strip() or not value["summary"].strip():
            raise ValueError("Wiki page content and summary must not be blank")

    contexts = []
    for source in snapshot["sources"]:
        context = source.get("source_context", {}).get("summary", {})
        contexts.append({
            "document_title": source["title"],
            "context": rewrite_markdown_text(
                context.get("summary_markdown", context.get("summary_line", "")),
                lambda part: CITATION.sub("", PAGE_LINK.sub(lambda m: m[2], part)),
            ),
        })
    prior_links = {target: ref for ref, target in links.items()}
    previous = rewrite_markdown_text(snapshot["content"], lambda part: CITATION.sub(
        "", PAGE_LINK.sub(lambda match: (
            f"[[{prior_links[match[1]]}|{match[2]}]]" if match[1] in prior_links else match[2]
        ), part)
    ))
    if tokens(previous) > model.settings.kb_wiki_input_tokens // 8:
        previous = "\n".join(line for line in previous.splitlines() if line.startswith("#"))
    data = {
            "language": snapshot["language"],
            "page": {
                "title": snapshot["title"], "type": snapshot["page_type"],
                **({"semantic_type": semantic_type, "type_definition": TYPES[semantic_type][1]}
                   if (semantic_type := snapshot.get("semantic_type")) else {}),
            },
            "previous_content": previous,
            "document_context": optional_items(contexts, model.settings.kb_wiki_input_tokens // 8),
            "evidence": [],
            "source_catalog": [
                {"ref": c["ref"], "document_title": c["document_title"]} for c in catalog
            ],
            "allowed_links": [
                {"link_ref": f"L{i + 1}", "title": p["title"], "type": p["type"]}
                for i, p in enumerate(selected_links)
            ],
    }
    available = model.settings.kb_wiki_input_tokens - request_tokens(
        "wiki_page_original_v2", data, EvidencePage
    ) - 256
    if available < 128:
        # Keep every required source; optional presentation metadata yields first.
        data.update(previous_content="", document_context=[], allowed_links=[])
        links = {}
        available = model.settings.kb_wiki_input_tokens - request_tokens(
            "wiki_page_original_v2", data, EvidencePage
        ) - 256
    if available < 128:
        raise WikiError("WIKI_CONTEXT_BUDGET_EXCEEDED", retryable=False)
    def page_evidence(values):
        return [{"text": item["text"], "source_refs": item["source_refs"]} for item in values]

    if request_tokens("wiki_page_original_v2", {**data, "evidence": page_evidence(items)},
                      EvidencePage) > model.settings.kb_wiki_input_tokens:
        items = compress(model, items, target=snapshot["title"],
                         language=snapshot["language"], limit=available)
    data["evidence"] = page_evidence(items)
    result = model.call("wiki_page_original_v2", data, EvidencePage, validate)
    content, targets = render_links(result["content_markdown"], links)
    content, added = link_mentions(content, snapshot["allowed_links"])
    targets.extend(added)
    return {"content": content, "summary": result["summary"], "links": targets}
