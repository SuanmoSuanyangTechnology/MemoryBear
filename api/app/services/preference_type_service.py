"""Read-only management display for the bundled preference ontologies."""

from app.core.memory.storage_services.preference_engine.ontology_registry import (
    BUNDLED_PREFERENCE_DOMAINS,
    PreferenceOntology,
    load_preference_ontology,
)


def _localized(values: dict[str, str], language: str) -> str:
    if language == "en":
        return values.get("en") or values.get("zh") or ""
    return values.get("zh") or values.get("en") or ""


def _bundled_summary(ontology: PreferenceOntology, language: str) -> dict:
    return {
        "domain": ontology.domain,
        "display_name": _localized(ontology.display["display_name"], language),
        "preference_count": len(ontology.subjects),
        "task_count": len(ontology.situation_keys),
        "readonly": True,
    }


def list_bundled_preference_types(language: str) -> dict:
    items = [
        _bundled_summary(load_preference_ontology(domain), language)
        for domain in BUNDLED_PREFERENCE_DOMAINS
    ]
    return {"items": items, "total": len(items)}


def bundled_preference_domain_exists(domain: str) -> bool:
    if domain not in BUNDLED_PREFERENCE_DOMAINS:
        return False
    load_preference_ontology(domain)
    return True


def get_bundled_preference_type(domain: str, language: str) -> dict | None:
    if domain not in BUNDLED_PREFERENCE_DOMAINS:
        return None
    ontology = load_preference_ontology(domain)
    display = ontology.display

    return {
        **_bundled_summary(ontology, language),
        "preference_categories": [
            {
                "key": key,
                "label": _localized(display["subjects"][key]["label"], language),
                "description": _localized(display["subjects"][key]["description"], language),
            }
            for key in ontology.subjects
        ],
        "situations": [
            {"key": key, "label": _localized(display["situations"][key], language)}
            for key in ontology.situation_keys
        ],
        "note": _localized(display["note"], language),
    }
