"""Jinja rendering for the preference P1/P2 prompts (API parity)."""

from __future__ import annotations

from src.application.ports.write.preference import PreferencePrompts
from src.prompts.loader import render_prompt


class JinjaPreferencePrompts(PreferencePrompts):
    def identify_prompt(
        self,
        *,
        domain: str,
        subjects_json: str,
        situation_keys_json: str,
        context_messages_json: str,
        current_user_message_json: str,
    ) -> str:
        return render_prompt(
            "p1_identify_preferences_domain_dynamic",
            domain=domain,
            subjects_json=subjects_json,
            situation_keys_json=situation_keys_json,
            context_messages_json=context_messages_json,
            current_user_message_json=current_user_message_json,
        )

    def plan_update_prompt(
        self,
        *,
        domain: str,
        existing_node_json: str,
        incoming_preference_json: str,
    ) -> str:
        return render_prompt(
            "p2_plan_preference_update_domain_dynamic",
            domain=domain,
            existing_node_json=existing_node_json,
            incoming_preference_json=incoming_preference_json,
        )


__all__ = ["JinjaPreferencePrompts"]