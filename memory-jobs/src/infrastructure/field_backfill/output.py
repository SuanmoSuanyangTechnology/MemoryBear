"""Validate one field and its supporting memory indices in the model output."""

# 结果校验：解析模型输出，检查场景、字段、操作及证据索引是否有效并去重。

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class BackfillFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["add"]
    domain: str
    field: str
    value: str = Field(min_length=1)
    ids: list[int] = Field(min_length=1)


class BackfillOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operations: list[BackfillFact]


def parse_backfill_output(
    raw: str, scene_name: str, field_key: str, memory_count: int
) -> list[str]:
    output = BackfillOutput.model_validate_json(raw, strict=True)
    facts = {}
    for operation in output.operations:
        if operation.domain != scene_name or operation.field != field_key:
            raise ValueError("Backfill returned a fact outside the requested field")
        if any(index < 1 or index > memory_count for index in operation.ids):
            raise ValueError("Backfill returned a memory index outside the requested field")
        value = operation.value.strip()
        if not value:
            raise ValueError("Backfill returned a blank fact")
        facts.setdefault(value.casefold(), f"{field_key} | | {value}")
    return list(facts.values())
