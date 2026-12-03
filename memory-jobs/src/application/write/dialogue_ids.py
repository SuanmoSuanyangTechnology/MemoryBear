"""Deterministic Dialogue node IDs, shared by every write path.

The ID is the MERGE key shared by the normal pipeline and the fast-write path, so
both must produce the same value for the same message. The rule is trivial but
load-bearing:

* agent/workflow rows carry ``conversation_id`` -> ``Dialog_{conv}_{seq}``;
* service_api/mcp rows have no conversation -> ``Dialog_{user}_{source}_{seq}``.
"""

from __future__ import annotations

#: Must not change: the two write paths MERGE on this prefix.
DIALOGUE_ID_PREFIX = "Dialog_"


def build_dialogue_id(
    conversation_id: str, message_seq: int, source: str, end_user_id: str
) -> str:
    """Build the deterministic Dialogue node id for one target message."""

    if conversation_id:
        return f"{DIALOGUE_ID_PREFIX}{conversation_id}_{message_seq}"
    return f"{DIALOGUE_ID_PREFIX}{end_user_id}_{source}_{message_seq}"


__all__ = ["DIALOGUE_ID_PREFIX", "build_dialogue_id"]
