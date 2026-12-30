"""The prefix every deterministic Dialogue node id starts with.

Both write paths MERGE on this value, so it is a single domain constant rather
than a literal repeated per layer.
"""

from __future__ import annotations

#: Must not change: the two write paths MERGE on this prefix.
DIALOGUE_ID_PREFIX = "Dialog_"

__all__ = ["DIALOGUE_ID_PREFIX"]
