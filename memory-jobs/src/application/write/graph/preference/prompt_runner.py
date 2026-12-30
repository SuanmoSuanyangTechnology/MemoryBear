"""Execute the P1/P2 preference prompts with closed-set validation.

Ported from ``preference_engine/prompt_runner.py`` to the blocking chat model.
"""

from __future__ import annotations

import json
from typing import Any

from src.application.ports.shared.chat_model import ChatModel
from src.application.ports.write.preference import (
    PreferenceOntology,
    PreferencePrompts,
)
from src.application.write.graph.preference.models import (
    IdentifiedPreference,
    PreferenceIdentification,
    PreferenceItem,
    PreferenceOperations,
)

_MAX_ONTOLOGY_ATTEMPTS = 3


class PreferencePromptRunner:
    def __init__(
        self,
        llm_client: ChatModel,
        prompts: PreferencePrompts,
        ontology: PreferenceOntology,
    ) -> None:
        self.llm_client = llm_client
        self.prompts = prompts
        self.ontology = ontology

    def identify(
        self,
        target_message: dict[str, Any],
        history_messages: list[dict[str, Any]],
    ) -> list[IdentifiedPreference]:
        prompt = self.prompts.identify_prompt(
            domain=self.ontology.domain,
            subjects_json=self.ontology.subjects_json,
            situation_keys_json=self.ontology.situation_keys_json,
            context_messages_json=json.dumps(
                [
                    {"role": item["role"], "content": item.get("content", "")}
                    for item in history_messages
                ],
                ensure_ascii=False,
            ),
            current_user_message_json=json.dumps(
                {
                    "role": target_message["role"],
                    "content": target_message.get("content", ""),
                },
                ensure_ascii=False,
            ),
        )
        # Transport failures are handled by the model client; only a returned
        # payload with out-of-ontology values is retried here.
        best_valid: list[IdentifiedPreference] = []
        for _ in range(_MAX_ONTOLOGY_ATTEMPTS):
            result = self.llm_client.call_structured(
                prompt,
                PreferenceIdentification,
                strict=True,
            )
            parsed = (
                result
                if isinstance(result, PreferenceIdentification)
                else PreferenceIdentification.model_validate(result)
            )
            valid = [
                item
                for item in parsed.preferences
                if item.mode in self.ontology.allowed_modes
                and item.subject in self.ontology.subjects
                and item.situation_key in self.ontology.situation_keys
            ]
            if len(valid) == len(parsed.preferences):
                return valid
            if len(valid) > len(best_valid):
                best_valid = valid
        if best_valid:
            return best_valid
        raise ValueError("P1 output contains values outside the preference ontology")

    def plan_update(
        self,
        existing_items: list[PreferenceItem],
        incoming: PreferenceItem,
    ) -> PreferenceOperations:
        prompt = self.prompts.plan_update_prompt(
            domain=self.ontology.domain,
            existing_node_json=json.dumps(
                {"preference_items": [item.model_dump() for item in existing_items]},
                ensure_ascii=False,
            ),
            incoming_preference_json=json.dumps(
                {"preference_items": [incoming.model_dump()]},
                ensure_ascii=False,
            ),
        )
        result = self.llm_client.call_structured(
            prompt,
            PreferenceOperations,
            strict=True,
        )
        return (
            result
            if isinstance(result, PreferenceOperations)
            else PreferenceOperations.model_validate(result)
        )


__all__ = ["PreferencePromptRunner"]