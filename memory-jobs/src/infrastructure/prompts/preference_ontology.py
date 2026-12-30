"""Load the bundled closed-set preference ontologies (API parity)."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from src.application.ports.write.preference import (
    PreferenceOntology,
    PreferenceOntologyLoader,
)

#: Bundled domains; the JSON files are byte-identical copies of the API's.
_RESOURCE_DIR = Path(__file__).resolve().parents[2] / "prompts" / "resources"
BUNDLED_PREFERENCE_DOMAINS = ("coding", "general")


@lru_cache(maxsize=len(BUNDLED_PREFERENCE_DOMAINS))
def load_preference_ontology(domain: str) -> PreferenceOntology:
    if domain not in BUNDLED_PREFERENCE_DOMAINS:
        raise ValueError(f"Unknown preference domain: {domain}")

    path = _RESOURCE_DIR / f"{domain}_preference_ontology.json"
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
        raise ValueError(
            f"Invalid closed sets or display keys for preference domain: {domain}"
        )

    return PreferenceOntology(
        domain=domain,
        subjects=subjects,
        situation_keys=situations,
        allowed_modes=modes,
        subjects_json=json.dumps(definition["subjects"], ensure_ascii=False),
        situation_keys_json=json.dumps(
            definition["situation_keys"], ensure_ascii=False
        ),
        display=display,
    )


class BundledPreferenceOntologyLoader(PreferenceOntologyLoader):
    def load(self, domain: str) -> PreferenceOntology:
        return load_preference_ontology(domain)


__all__ = [
    "BUNDLED_PREFERENCE_DOMAINS",
    "BundledPreferenceOntologyLoader",
    "load_preference_ontology",
]