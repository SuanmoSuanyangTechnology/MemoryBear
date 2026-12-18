"""Prompt rendering for the graph-write extraction steps (API parity)."""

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
        definitions: Mapping[str, Any],
        json_schema: Mapping[str, Any],
        granularity: int | None = None,
        include_dialogue_context: bool = False,
        dialogue_content: str | None = None,
        max_dialogue_chars: int | None = None,
        language: str = "zh",
        input_json: Mapping[str, Any] | None = None,
    ) -> str:
        from src.prompts.loader import render_prompt

        ctx = None
        if include_dialogue_context and dialogue_content:
            try:
                if isinstance(max_dialogue_chars, int) and max_dialogue_chars > 0:
                    ctx = dialogue_content[:max_dialogue_chars]
                else:
                    ctx = dialogue_content
            except Exception:  # noqa: BLE001
                ctx = dialogue_content
        return render_prompt(
            "extract_statement_temporal",
            inputs={"chunk": chunk_content},
            input_json=_dumps(input_json) if input_json else "{}",
            definitions=definitions,
            json_schema=json_schema,
            granularity=granularity,
            include_dialogue_context=include_dialogue_context,
            dialogue_context=ctx,
            language=language,
        )

    def triplet_extraction(
        self,
        *,
        statement: str,
        chunk_content: str | None = None,
        json_schema: Mapping[str, Any] | None = None,
        predicate_instructions: Mapping[str, Any] | None = None,
        language: str = "zh",
        ontology_types: Any = None,
        speaker: str | None = None,
        input_json: Mapping[str, Any] | None = None,
        has_unsolved_reference: bool = False,
    ) -> str:
        from src.prompts.loader import render_prompt

        ontology_type_section = None
        ontology_type_names: list[str] = []
        type_hierarchy_hints: list[str] = []
        if ontology_types and getattr(ontology_types, "types", None):
            ontology_type_section = ontology_types.to_prompt_section()
            ontology_type_names = ontology_types.get_type_names()
            type_hierarchy_hints = ontology_types.get_type_hierarchy_hints()
        return render_prompt(
            "extract_triplet",
            statement=statement,
            statement_text=statement,
            chunk_content=chunk_content,
            json_schema=json_schema,
            predicate_instructions=predicate_instructions,
            language=language,
            ontology_types=ontology_type_section,
            ontology_type_names=ontology_type_names,
            type_hierarchy_hints=type_hierarchy_hints,
            speaker=speaker,
            input_json=_dumps(input_json) if input_json else "{}",
            has_unsolved_reference=has_unsolved_reference,
        )

    def statement_classification(
        self, *, statement_text: str, language: str
    ) -> str:
        from src.prompts.loader import render_prompt

        return render_prompt(
            "statement_classification_fallback",
            input_json=_dumps({"statement_text": statement_text}),
            language=language,
        )

    def memory_summary(
        self, *, chunk_texts: str, max_words: int, language: str
    ) -> str:
        from src.prompts.loader import render_prompt

        return render_prompt(
            "neo4j_memory_summary",
            chunk_texts=chunk_texts,
            max_words=max_words,
            language=language,
        )


__all__ = ["JinjaGraphExtractionPrompts"]