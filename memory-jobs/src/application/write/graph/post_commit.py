"""Post-commit side effects of one graph write.

These run only after the Neo4j transaction is durable, and none of them may fail
the write — the memory is already stored, and a bookkeeping miss is recoverable
while a spurious failure would look like a lost write. Each step is guarded
individually so one broken adapter cannot skip the others.

Ported from the tail of the API's ``write_message_task``:

* ``write_message:last_done:{end_user_id}`` — the stamp the implicit-profile
  batch filters on;
* ``end_users.write_time`` — what the reflection batch reads to find active
  users;
* ``end_users.memory_count`` — the authoritative Neo4j total, so the number a
  reader sees matches the graph.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from src.application.ports.write.graph import WriteGraphPayload

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class GraphPostCommitHooks:
    """Run every after-write bookkeeping step, best effort."""

    mark_done: Callable[[str], None]
    touch_write_time: Callable[[str], None]
    sync_memory_count: Callable[[str], None]

    def __call__(self, payload: WriteGraphPayload, dialogue_id: str) -> None:
        del dialogue_id  # the hooks act on the user, not the message
        for name, step in (
            ("write_completion", self.mark_done),
            ("write_time", self.touch_write_time),
            ("memory_count", self.sync_memory_count),
        ):
            try:
                step(payload.end_user_id)
            except Exception as exc:  # noqa: BLE001 - never fail a committed write
                logger.warning(
                    "post-commit hook failed: hook=%s end_user=%s error=%s",
                    name,
                    payload.end_user_id,
                    exc,
                )


__all__ = ["GraphPostCommitHooks"]
