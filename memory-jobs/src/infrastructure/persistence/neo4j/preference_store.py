"""Neo4j persistence for :Preference buckets with projection events (API parity).

Ported from ``api/app/core/memory/storage/custom/preference.py`` to the
blocking driver. Every create/update publishes one ``Preference`` UPSERT to
the storage outbox, exactly like the API producer.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from src.application.ports.write.preference import (
    PreferenceItemLike,
    PreferenceNode,
    PreferenceStore,
)
from src.domain.shared.clock import utc_now_naive
from src.domain.write.graph.models import parse_historical_datetime

logger = logging.getLogger(__name__)

_GET_PREFERENCE = """
MATCH (n:Preference {
    end_user_id: $end_user_id,
    domain: $domain,
    subject: $subject,
    situation_key: $situation_key
})
RETURN properties(n) AS node
"""

_CREATE_PREFERENCE = """
MERGE (n:Preference {
    end_user_id: $end_user_id,
    domain: $domain,
    subject: $subject,
    situation_key: $situation_key
})
ON CREATE SET
    n.id = $node_id,
    n.mode = $modes,
    n.preference_text = $texts,
    n.preference_text_all = $text_all,
    n.status = 'active',
    n.created_at = $created_at,
    n.updated_at = $updated_at,
    n._creation_marker = $marker
WITH n, n._creation_marker = $marker AS created
REMOVE n._creation_marker
RETURN properties(n) AS node, created
"""

_UPDATE_PREFERENCE = """
MATCH (n:Preference {
    end_user_id: $end_user_id,
    domain: $domain,
    subject: $subject,
    situation_key: $situation_key
})
SET n.mode = $modes,
    n.preference_text = $texts,
    n.preference_text_all = $text_all,
    n.updated_at = $updated_at
RETURN properties(n) AS node
"""


def _to_native(value: Any) -> Any:
    if value is None:
        return value
    if hasattr(value, "to_native"):
        return value.to_native()
    if isinstance(value, Mapping):
        return {key: _to_native(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_native(item) for item in value]
    items = getattr(value, "items", None)
    if callable(items):
        try:
            return {key: _to_native(item) for key, item in items()}
        except Exception:  # noqa: BLE001
            return value
    return value


def _as_datetime(value: Any) -> datetime:
    parsed = parse_historical_datetime(value)
    if isinstance(parsed, datetime):
        return parsed
    raise ValueError(f"invalid preference timestamp: {value!r}")


def _node_from_properties(raw: Mapping[str, Any]) -> PreferenceNode:
    data = _to_native(dict(raw))
    modes = tuple(str(item) for item in (data.get("mode") or ()))
    texts = tuple(str(item) for item in (data.get("preference_text") or ()))
    if len(modes) != len(texts):
        raise ValueError("Preference node mode/text arrays have different lengths")
    return PreferenceNode(
        id=str(data["id"]),
        end_user_id=str(data["end_user_id"]),
        domain=str(data["domain"]),
        subject=str(data["subject"]),
        situation_key=str(data["situation_key"]),
        mode=modes,
        preference_text=texts,
        preference_text_all=(
            str(data["preference_text_all"])
            if data.get("preference_text_all") is not None
            else None
        ),
        status=str(data.get("status") or "active"),
        created_at=_as_datetime(data.get("created_at")),
        updated_at=_as_datetime(data.get("updated_at")),
    )


class Neo4jPreferenceStore(PreferenceStore):
    """Read/merge one preference bucket per ``(user, domain, subject, situation)``."""

    def __init__(
        self,
        client_provider: Callable[[], Any],
        *,
        publish: Callable[[str], None] | None = None,
    ) -> None:
        self._client_provider = client_provider
        self._publish = publish

    def get(
        self,
        *,
        end_user_id: str,
        domain: str,
        subject: str,
        situation_key: str,
    ) -> PreferenceNode | None:
        with self._client_provider().session() as session:
            rows = session.run(
                _GET_PREFERENCE,
                end_user_id=end_user_id,
                domain=domain,
                subject=subject,
                situation_key=situation_key,
            ).data()
        if not rows:
            return None
        return _node_from_properties(rows[0]["node"])

    def create_if_absent(
        self,
        *,
        end_user_id: str,
        domain: str,
        subject: str,
        situation_key: str,
        items: Sequence[PreferenceItemLike],
    ) -> tuple[PreferenceNode, bool]:
        marker = uuid.uuid4().hex
        node_id = str(uuid.uuid4())
        texts = [item.preference_text for item in items]
        modes = [item.mode for item in items]

        def create_tx(tx: Any) -> dict[str, Any]:
            now = utc_now_naive()
            result = tx.run(
                _CREATE_PREFERENCE,
                end_user_id=end_user_id,
                domain=domain,
                subject=subject,
                situation_key=situation_key,
                node_id=node_id,
                modes=modes,
                texts=texts,
                text_all=f"{','.join(texts)}." if texts else None,
                marker=marker,
                created_at=now,
                updated_at=now,
            )
            record = result.single(strict=True)
            return record.data()

        with self._client_provider().session() as session:
            row = session.execute_write(create_tx)
        node = _node_from_properties(row["node"])
        created = bool(row["created"])
        if created and self._publish is not None:
            self._publish(node.id)
        return node, created

    def update(
        self,
        node: PreferenceNode,
        items: Sequence[PreferenceItemLike],
    ) -> PreferenceNode | None:
        texts = [item.preference_text for item in items]
        modes = [item.mode for item in items]

        def update_tx(tx: Any) -> dict[str, Any] | None:
            result = tx.run(
                _UPDATE_PREFERENCE,
                end_user_id=node.end_user_id,
                domain=node.domain,
                subject=node.subject,
                situation_key=node.situation_key,
                modes=modes,
                texts=texts,
                text_all=f"{','.join(texts)}." if texts else None,
                updated_at=utc_now_naive(),
            )
            record = result.single()
            return record.data() if record else None

        with self._client_provider().session() as session:
            row = session.execute_write(update_tx)
        if row is None:
            return None
        saved = _node_from_properties(row["node"])
        if self._publish is not None:
            self._publish(saved.id)
        return saved


__all__ = [
    "Neo4jPreferenceStore",
    "_CREATE_PREFERENCE",
    "_GET_PREFERENCE",
    "_UPDATE_PREFERENCE",
    "_to_native",
]