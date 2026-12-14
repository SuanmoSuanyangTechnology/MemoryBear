"""Shared defaults for model parameters.

Leaf module by design: it imports nothing from the service so that both the
schema layer (`schemas/`, `models/`) and the runtime call sites (`services/`,
`workflow/nodes/`) can reference the same value without creating an import
cycle, and changing a default is a one-line edit rather than a search across
seven files.

Why 8000 rather than the historical 2000/1000: with deep thinking enabled the
reasoning content competes with the answer for the same output budget, and a
2048/2000 cap on large documents was seen to produce an empty answer body
(reported as code 7007 LLM_EMPTY_RESPONSE). The frontend sliders already use
8000, so this keeps the backend aligned with what the UI shows.
"""

from __future__ import annotations

# Max output tokens for every app kind and workflow LLM-ish node.
DEFAULT_MAX_TOKENS = 8000

__all__ = ["DEFAULT_MAX_TOKENS"]