"""Render the unchanged P1V prompt using the scene resource loader."""

from jinja2 import Template

from src.application.ports.scene_summary import SceneSummaryPrompts
from src.infrastructure.prompts.scene_community_resources import load_scene_community_prompt


class FrozenSceneSummaryPrompts(SceneSummaryPrompts):
    def summary(self, serialized_messages: str) -> str:
        return Template(load_scene_community_prompt("p1v_scene_value_summary_v1.jinja2")).render(
            scene_messages=serialized_messages
        )
