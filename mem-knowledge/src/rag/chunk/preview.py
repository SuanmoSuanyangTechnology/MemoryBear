"""Bounded synchronous preview parsing for interface requests."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from io import BytesIO
from pathlib import Path
from typing import Any

from ...errors import KnowledgeError, public_text
from ..models.chunk import ChildDocumentChunk, DocumentChunk
from .limits import CHUNK_TOKEN_CEILING
from .token_utils import split_characters, split_chunk_text

_HTML_TAG = re.compile(r"<[^>]+>")


def _decode_text(binary: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return binary.decode(encoding)
        except UnicodeDecodeError:
            continue
    return binary.decode("utf-8", errors="replace")


def _flatten_json(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                yield from _flatten_json(item)
            elif item is not None:
                yield f"{key}: {item}"
    elif isinstance(value, list):
        for item in value:
            yield from _flatten_json(item)
    elif value is not None:
        yield str(value)


def _extract_text(filename: str, binary: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(BytesIO(binary))
        return "\n\n".join((page.extract_text() or "") for page in reader.pages[:5])
    if suffix == ".docx":
        from docx import Document

        document = Document(BytesIO(binary))
        parts = [paragraph.text for paragraph in document.paragraphs if paragraph.text]
        for table in document.tables:
            for row in table.rows:
                parts.append("\t".join(cell.text for cell in row.cells if cell.text))
        return "\n".join(parts)
    if suffix == ".pptx":
        from pptx import Presentation

        presentation = Presentation(BytesIO(binary))
        return "\n\n".join(
            "\n".join(
                shape.text
                for shape in slide.shapes
                if getattr(shape, "has_text_frame", False) and shape.text
            )
            for slide in presentation.slides[:5]
        )
    if suffix in {".xlsx", ".xls"}:
        return _extract_spreadsheet(binary)
    if suffix == ".json":
        try:
            return "\n".join(_flatten_json(json.loads(_decode_text(binary))))
        except json.JSONDecodeError as exc:
            raise KnowledgeError.from_code(
                "KB_JSON_DOCUMENT_INVALID",
            ) from exc
    if suffix in {".html", ".htm"}:
        from bs4 import BeautifulSoup

        return BeautifulSoup(_decode_text(binary), "html.parser").get_text("\n")
    if suffix == ".csv":
        from .spreadsheet import iter_document_csv_rows

        rows = iter_document_csv_rows(_decode_text(binary))
        return "\n".join("\t".join(cell for cell in row if cell) for row in rows)
    if suffix in {
        ".txt",
        ".md",
        ".markdown",
        ".log",
        ".xml",
        ".yaml",
        ".yml",
        ".py",
        ".js",
        ".java",
        ".c",
        ".cpp",
        ".h",
        ".php",
        ".go",
        ".ts",
        ".sh",
        ".cs",
        ".kt",
        ".sql",
        ".jsonl",
        ".ldjson",
    }:
        return _decode_text(binary)
    raise KnowledgeError.from_code(
        "KB_PREVIEW_FILE_TYPE_UNSUPPORTED",
        params={"file_type": public_text(suffix or "unknown")},
    )


def _extract_spreadsheet(binary: bytes) -> str:
    from .spreadsheet import iter_excel_sheets

    rows: list[str] = []
    for title, sheet in iter_excel_sheets(binary, data_only=True):
        rows.append(title)
        for row in sheet:
            values = [str(value) for value in row if value not in (None, "")]
            if values:
                rows.append("\t".join(values))
    return "\n".join(rows)


def _split_tokens(text: str, limit: int) -> list[str]:
    return [part.strip() for part in split_chunk_text(text, limit) if part.strip()]


def _split_normal(text: str, parser_config: dict[str, Any]) -> list[str]:
    delimiter = parser_config.get("delimiter")
    if size := parser_config.get("max_chars"):
        from .delimiters import split_by_delimiters

        return [
            piece
            for segment in split_by_delimiters(text, delimiter)
            for window in split_characters(segment, size, parser_config.get("overlap_chars", 0))
            for piece in split_chunk_text(window, CHUNK_TOKEN_CEILING)
            if piece.strip()
        ]
    limit = max(int(parser_config.get("chunk_token_num") or 128), 1)
    parts = text.split(delimiter) if delimiter else [text]
    result = [
        chunk for part in parts if part.strip() for chunk in _split_tokens(part.strip(), limit)
    ]
    return result or _split_tokens(text, limit)


def _parent_child_preview(
    text: str,
    parser_config: dict[str, Any],
) -> list[DocumentChunk]:
    parent_delimiter = parser_config.get("parent_chunk_delimiter") or "\n\n"
    child_limit = max(int(parser_config.get("chunk_token_num") or 128), 1)
    parents = [part.strip() for part in text.split(parent_delimiter) if part.strip()]
    if not parents and text.strip():
        parents = [text.strip()]
    split = _split_tokens
    if size := parser_config.get("max_chars"):
        child_limit = size

        def split(value: str, limit: int) -> list[str]:
            return [
                part
                for window in split_characters(value, limit)
                for part in split_chunk_text(window, CHUNK_TOKEN_CEILING)
            ]

        if parser_config.get("parent_chunk_mode") == "full-doc":
            parents = [text[:10000]]
        else:
            parents = [
                piece
                for parent in parents
                for piece in split_characters(parent, parser_config.get("parent_max_chars", 1024))
            ]
    result = []
    child_sort_id = 0
    for parent_sort_id, parent in enumerate(parents):
        children = []
        for child in split(parent, child_limit):
            if not child.strip():
                continue
            children.append(
                ChildDocumentChunk(
                    page_content=child,
                    metadata={"chunk_type": "child", "sort_id": child_sort_id},
                )
            )
            child_sort_id += 1
        if not children:
            continue
        result.append(
            DocumentChunk(
                page_content=parent,
                metadata={"chunk_type": "parent", "sort_id": parent_sort_id},
                children=children,
            )
        )
    return result


def preview_binary(
    filename: str,
    binary: bytes,
    parser_config: dict[str, Any] | None,
) -> list[DocumentChunk]:
    """Parse one in-memory file without importing task orchestration."""

    config = dict(parser_config or {})
    text = _extract_text(filename, binary)
    if config.get("parent_child_mode") or config.get("chunk_mode") == "parent_child":
        return _parent_child_preview(text, config)
    return [
        DocumentChunk(
            page_content=content,
            metadata={"chunk_type": "chunk", "sort_id": index},
            children=[],
        )
        for index, content in enumerate(_split_normal(text, config))
    ]


__all__ = ["preview_binary"]
