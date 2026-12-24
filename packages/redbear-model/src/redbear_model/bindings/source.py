"""各业务只收集自己的本地数据。一次处理同表所有变更，不逐条调用模型服务。"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from .contracts import Binding, Owner, Query, References

MODALITIES = {"vision": "image", "audio": "audio", "video": "video"}


class Source:
    def __init__(
        self,
        db: Session,
        owner: Owner,
        query: Query,
        changed: str | None = None,
        ids: Sequence[UUID] = (),
    ) -> None:
        self.db = db
        self.query = query
        self.changed = changed
        self.ids = list(ids)
        self.wanted = set(query.model_ids) if query.model_ids is not None else None
        self.data = References(
            owner=owner,
            tenant_id=query.tenant_id,
            complete=True,
            workspace_ids=query.workspace_ids,
            bindings=[],
        )

    def rows(self, sql: str, key: str = "") -> Any:
        # 列名和查询均为各业务内的常量。写入侧只读取本批变更，读侧按空间范围查询。
        if self.changed and key:
            sql += f" AND {key} = ANY(:changed)"
        return self.db.execute(
            text(sql),
            {
                "tenant": self.query.tenant_id,
                "public": self.query.public,
                "spaces": self.query.workspace_ids,
                "changed": self.ids,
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
        location: str,
        *,
        label: str | None = None,
        version: int | None = None,
        params: dict | None = None,
        effective: bool = True,
        index: list | None = None,
    ) -> None:
        if value is None or value == "":
            return
        try:
            mid = UUID(str(value).strip())
        except ValueError:
            if self.query.preview:
                self.data.invalid.append(location)
            return
        if self.wanted is not None and mid not in self.wanted:
            return
        if self.query.preview and location:
            self.data.locations.setdefault(mid, []).append(location)
            if index is not None:
                self.data.indexes[location] = index
        if not effective:
            return
        params = params or {}
        modality = MODALITIES.get(kind, "text")
        if kind == "llm" and params.get("vision") is True:
            modality = "image"
        features = []
        if kind == "llm" and (
            params.get("tools")
            or params.get("inference_mode") == "function_calling"
            or (params.get("orchestration_mode") == "supervisor_loop" and params.get("sub_agents"))
        ):
            features.append("function_call")
        nested = params.get("model_parameters") or {}
        if (
            nested.get("deep_thinking")
            or nested.get("thinking_budget_tokens") is not None
            or (params.get("thinking") or {}).get("enable") is True
        ):
            features.append("thinking")
        if (
            nested.get("json_output")
            or params.get("json_output")
            or params.get("structured_output")
        ):
            features.append("json_output")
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
                modality=modality,
                features=features,
            )
        )

    def prior(self, *values: object) -> None:
        for value in values:
            if value is not None:
                try:
                    mid = UUID(str(value))
                except ValueError:
                    continue
                if self.wanted is None or mid in self.wanted:
                    self.data.prior.append(mid)
