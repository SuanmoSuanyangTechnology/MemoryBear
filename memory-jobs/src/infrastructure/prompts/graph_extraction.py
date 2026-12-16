"""Prompt rendering for the graph-write extraction steps.

The templates already live under ``src/prompts/templates/``; this adapter only
assembles their context, so the wording stays in the template files and a prompt
edit never means touching Python.

The three prompts mirror the API's extraction engine field for field — the
templates are the same files, and the JSON each prompt receives is the same
shape, so a model answering one path answers the other identically.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any


def _dumps(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False)


class JinjaGraphExtractionPrompts:
    """Render the extraction prompts from the shipped Jinja templates."""

    def statement_extraction(
        self,
        *,
        chunk_content: str,
        input_json: Mapping[str, Any],
        language: str,
    ) -> str:
        """The statement-extraction prompt for one chunk."""

        from src.prompts.loader import render_prompt

        return render_prompt(
            "extract_statement_temporal",
            inputs={"chunk": chunk_content},
            input_json=_dumps(input_json),
            language=language,
        )

    def triplet_extraction(
        self,
        *,
        statement: str,
        speaker: str,
        input_json: Mapping[str, Any],
        language: str,
    ) -> str:
        """The triplet-extraction prompt for one statement."""

        from src.prompts.loader import render_prompt

        return render_prompt(
            "extract_triplet",
            statement=statement,
            statement_text=statement,
            speaker=speaker,
            input_json=_dumps(input_json),
            language=language,
        )

    def statement_classification(
        self,
        *,
        statement_text: str,
        language: str,
    ) -> str:
        """The fallback classifier prompt for one statement."""

        from src.prompts.loader import render_prompt

        return render_prompt(
            "statement_classification_fallback",
            input_json=_dumps({"statement_text": statement_text}),
            language=language,
        )

    def memory_summary(
        self, *, chunk_texts: str, max_words: int, language: str
    ) -> str:
        """The episodic-summary prompt for one chunk."""

        from src.prompts.loader import render_prompt

        return render_prompt(
            "neo4j_memory_summary",
            chunk_texts=chunk_texts,
            max_words=max_words,
            language=language,
        )


__all__ = ["JinjaGraphExtractionPrompts"]
