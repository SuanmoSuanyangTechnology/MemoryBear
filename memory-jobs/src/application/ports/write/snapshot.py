"""Port for write-pipeline debug snapshots.

The API writes each extraction stage as a JSON object into shared storage
(``extract_snapshot/<end_user_id>/.../<stage>.json``). The worker does not own
storage credentials; it hands the rendered JSON to an uploader bound to the
deployment's storage backend.
"""

from __future__ import annotations

from typing import Any, Protocol


class SnapshotUploader(Protocol):
    """Store one snapshot object at an explicit storage key."""

    def upload(
        self,
        *,
        object_key: str,
        content: bytes,
        content_type: str,
    ) -> Any: ...


class SnapshotRecorder(Protocol):
    """Semantic hooks called by the graph-write pipeline at each stage."""

    def record_pruning_results(self, pruning_records: list[Any]) -> None: ...

    def record_stage_outputs(self, stage_outputs: dict[str, Any] | None) -> None: ...

    def record_graph_before_dedup(self, graph: Any) -> None: ...

    def record_dedup_result(self, dedup_result: Any) -> None: ...

    def record_summary(self, stats: dict[str, int]) -> None: ...


__all__ = ["SnapshotRecorder", "SnapshotUploader"]
