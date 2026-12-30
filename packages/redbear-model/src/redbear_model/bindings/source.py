"""各业务在本地批量收集指定范围的模型引用。"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from .contracts import Binding, Owner, Query, References

MODALITIES = {"vision": "image", "audio": "audio", "video": "video"}


class Source:
    def __init__(self, db: Session, owner: Owner, query: Query) -> None:
        self.db = db
        self.query = query
        self.wanted = set(query.model_ids) if query.model_ids is not None else None
        self.data = References(
            owner=owner,
            tenant_id=query.tenant_id,
            complete=True,
            workspace_ids=query.workspace_ids,
            bindings=[],
        )

    def rows(self, sql: str) -> Any:
        return self.db.execute(
            text(sql),
            {
                "tenant": self.query.tenant_id,
                "public": self.query.public,
                "spaces": self.query.workspace_ids,
                "models": self.query.model_ids,
            },
        ).mappings()

    def add(
        self,
        value: object,
        source: str,
        obj: UUID,
        space: UUID | None,
        slot: str,
        kind: str,
        *,
        label: str | None = None,
        version: int | None = None,
    ) -> None:
        if value is None or value == "":
            return
        try:
            mid = UUID(str(value).strip())
        except ValueError:
            return
        if self.wanted is not None and mid not in self.wanted:
            return
        self.data.bindings.append(
            Binding(
                model_id=mid,
                workspace_id=space,
                source=source,
                object_id=obj,
                slot=slot,
                label=label if space == self.query.workspace_id else None,
                version=version,
                family="llm" if kind in MODALITIES or kind == "chat" else kind,
            )
        )
