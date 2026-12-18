"""Preference side branch of the normal graph write (API parity)."""

from src.application.write.graph.preference.engine import (
    PreferenceEngine,
    build_preference_display_event,
    build_preference_snapshot,
)
from src.application.write.graph.preference.gating import (
    API_MCP_PREFERENCE_DOMAIN,
    resolve_effective_preference_domain,
)
from src.application.write.graph.preference.keyword_gate import (
    KeywordGateResult,
    effective_keywords,
    match_preference_keywords,
    normalize_keyword,
)
from src.application.write.graph.preference.models import (
    AddOperation,
    DeleteOperation,
    IdentifiedPreference,
    PreferenceIdentification,
    PreferenceItem,
    PreferenceOperations,
    PreferenceProcessorResult,
    UpdateOperation,
)
from src.application.write.graph.preference.processor import (
    InvalidPreferenceOperations,
    PreferenceProcessor,
    apply_preference_operations,
)
from src.application.write.graph.preference.prompt_runner import (
    PreferencePromptRunner,
)

__all__ = [
    "API_MCP_PREFERENCE_DOMAIN",
    "AddOperation",
    "DeleteOperation",
    "IdentifiedPreference",
    "InvalidPreferenceOperations",
    "KeywordGateResult",
    "PreferenceEngine",
    "PreferenceIdentification",
    "PreferenceItem",
    "PreferenceOperations",
    "PreferenceProcessor",
    "PreferenceProcessorResult",
    "PreferencePromptRunner",
    "UpdateOperation",
    "apply_preference_operations",
    "build_preference_display_event",
    "build_preference_snapshot",
    "effective_keywords",
    "match_preference_keywords",
    "normalize_keyword",
    "resolve_effective_preference_domain",
]