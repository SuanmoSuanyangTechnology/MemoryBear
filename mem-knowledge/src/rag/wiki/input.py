"""Read the existing source chunks and retain deterministic evidence handles."""

from __future__ import annotations

from ...repositories.chunk_reads import read_source_chunks
from ..chunk.token_utils import split_by_token_limit
from ..models.chunk import chunk_retrieval_content
from .config import WikiError, fingerprint
from .contracts import Candidates
from .model import request_tokens, tokens


def normalize_chunks(chunks):
    by_id = {str(c.metadata.get("doc_id") or c.metadata.get("chunk_id")): c for c in chunks}
    sources, seen = [], set()
    parents = {key: c.page_content.replace("\x00", "") for key, c in by_id.items()
               if c.metadata.get("chunk_type") == "parent"}
    for chunk_id, chunk in by_id.items():
        meta = chunk.metadata
        if chunk_id in {"None", ""}:
            raise WikiError("WIKI_SOURCE_ID_MISSING", retryable=False)
        if meta.get("unit_kind") not in {None, "chunk_record"}:
            continue
        if meta.get("chunk_type") == "qa" and meta.get("source_chunk_id") in by_id:
            # Automatically derived QA is a retrieval aid, not an independent fact.
            continue
        parent = parents.get(str(meta.get("parent_id")))
        text = chunk_retrieval_content(chunk)
        if meta.get("chunk_type") == "qa":
            text = f"Question: {meta.get('question', '')}\nAnswer: {meta.get('answer', '')}"
        # PostgreSQL JSONB 不接受 NUL；仅清理 Wiki 快照，保留原始检索块。
        text = text.replace("\x00", "").strip()
        if parent and text and text in parent:
            continue
        if not text:
            continue
        identity = (text, str(meta.get("parent_id") or chunk_id))
        if identity in seen:
            continue
        seen.add(identity)
        sources.append(
            {"text": text, "chunk_id": chunk_id,
             "heading": str(meta.get("heading") or "").replace("\x00", "")}
        )
    return sources


async def read_sources(runtime, kb_id, document_id, *, delivery=None):
    chunks = await read_source_chunks(runtime, kb_id, document_id, wiki_delivery=delivery)
    if chunks is None:
        raise WikiError("WIKI_SOURCE_NOT_VISIBLE")
    return normalize_chunks(chunks)


def segment_sources(sources, settings, snapshot=None):
    budget = getattr(settings, "kb_wiki_segment_tokens", settings.kb_wiki_input_tokens // 3)
    if snapshot:
        fixed = {"language": snapshot["language"], "document_title": snapshot["title"],
                 "extraction_focus": snapshot["extract_prompt"], "sources": []}
        budget = min(budget, settings.kb_wiki_input_tokens
                     - request_tokens("wiki_candidates_v1", fixed, Candidates) - 128)
    if budget < 128:
        raise WikiError("WIKI_CONTEXT_BUDGET_EXCEEDED", retryable=False)
    pieces = []
    for source in sources:
        text_budget = budget - tokens({**source, "text": "", "ref": "S000000"}) - 16
        if text_budget < 1:
            raise WikiError("WIKI_CONTEXT_BUDGET_EXCEEDED", retryable=False)
        for text in split_by_token_limit(source["text"], text_budget, disallowed_special=()):
            pieces.append({**source, "ref": f"S{len(pieces) + 1}", "text": text})
    segments, current = [], []
    for item in pieces:
        if current and tokens([*current, item]) > budget:
            segments.append(current)
            current = []
        current.append(item)
    if current:
        segments.append(current)
    if len(segments) > settings.kb_wiki_max_segments:
        raise WikiError("WIKI_SOURCE_BUDGET_EXCEEDED", retryable=False)
    return segments, {item["ref"]: item for item in pieces}, fingerprint(sources)
