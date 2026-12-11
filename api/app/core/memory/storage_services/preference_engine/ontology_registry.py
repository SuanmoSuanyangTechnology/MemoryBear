"""Load the bundled definitions shared by the preference engine and management UI."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

# 企业版展示副本：memory-enterprise/src/infrastructure/ontology/data/preference_types_display.json；修改 coding/general 本体时必须同步。
_PROMPT_DIR = Path(__file__).parent / "prompts"
BUNDLED_PREFERENCE_DOMAINS = ("coding", "general")


@dataclass(frozen=True)
class PreferenceOntology:
    domain: str
    subjects: tuple[str, ...]
    situation_keys: tuple[str, ...]
    allowed_modes: tuple[str, ...]
    subjects_json: str
    situation_keys_json: str
    display: dict


@lru_cache(maxsize=len(BUNDLED_PREFERENCE_DOMAINS))
def load_preference_ontology(domain: str) -> PreferenceOntology:
    if domain not in BUNDLED_PREFERENCE_DOMAINS:
        raise ValueError(f"Unknown preference domain: {domain}")

    path = _PROMPT_DIR / f"{domain}_preference_ontology.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    if (
        payload["ontology_id"] != "preference"
        or payload["deterministic_fields"]["domain"] != domain
    ):
        raise ValueError(f"Invalid preference ontology: {domain}")

    definition = payload["domains"][domain]
    subjects = tuple(item["key"] for item in definition["subjects"])
    situations = tuple(item["key"] for item in definition["situation_keys"])
    modes = tuple(payload["allowed_modes"])
    display = definition["display"]
    if (
        not subjects
        or len(subjects) != len(set(subjects))
        or len(situations) != len(set(situations))
        or "global" not in situations
        or len(modes) != 3
        or set(modes) != {"positive", "negative", "relative"}
        or set(display["subjects"]) != set(subjects)
        or set(display["situations"]) != set(situations)
    ):
        raise ValueError(f"Invalid closed sets or display keys for preference domain: {domain}")

    return PreferenceOntology(
        domain=domain,
        subjects=subjects,
        situation_keys=situations,
        allowed_modes=modes,
        subjects_json=json.dumps(definition["subjects"], ensure_ascii=False),
        situation_keys_json=json.dumps(definition["situation_keys"], ensure_ascii=False),
        display=display,
    )
