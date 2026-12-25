"""Validate a one-field extraction before any persistent writes."""

from time import monotonic
from typing import Literal

from neo4j import Query
from pydantic import BaseModel, ConfigDict, Field

from src.infrastructure.model_service import StructResponse
from src.prompts.loader import render_prompt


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


def render_backfill_prompt(scene_name, field_key, field_label, rule, memories):
    return render_prompt(
        "backfill_user_metadata_v3.0",
        domain=scene_name,
        field_key=field_key,
        field_label=field_label,
        rule=rule,
        memories=[{"id": index, "text": memory} for index, memory in enumerate(memories, 1)],
    )


def parse_backfill_output(raw, scene_name, field_key, memory_count):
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


_CANDIDATES = """
MATCH (s:Statement {end_user_id: $user_id})
WHERE s.delete_at IS NULL
  AND CASE WHEN toUpper(trim(coalesce(toString(s.created_at), ''))) IN ['', 'NULL']
           THEN false ELSE datetime(s.created_at) <= datetime($cutoff) END
  AND CASE WHEN toUpper(trim(coalesce(toString(s.invalid_at), ''))) IN ['', 'NULL']
           THEN true ELSE datetime(s.invalid_at) > datetime() END
  AND CASE WHEN toUpper(trim(coalesce(toString(s.expired_at), ''))) IN ['', 'NULL']
           THEN true ELSE datetime(s.expired_at) > datetime() END
WITH s, trim(coalesce(s.statement, s.text, '')) AS content
WHERE content <> ''
WITH s, content, CASE
    WHEN s.statement_embedding IS NOT NULL AND size(s.statement_embedding) = size($embedding)
    THEN vector.similarity.cosine(s.statement_embedding, $embedding)
    WHEN any(term IN $terms WHERE toLower(content) CONTAINS term) THEN 0.5
    ELSE 0.0 END AS relevance
WHERE relevance > 0
RETURN s.id AS id, content
ORDER BY relevance DESC, s.id
LIMIT 40
"""


def remaining_seconds(deadline):
    # threads 池不强制终止 Celery 超时任务，各下游调用共用本次领取的预算。
    remaining = deadline - monotonic()
    if remaining < 1:
        raise TimeoutError("backfill attempt expired")
    return remaining


def extract_facts(models, graph, task, user_id, llm_id, embedding_id, deadline):
    rule = task.target_rule
    examples = rule.get("query_examples") or rule.get("include_examples") or []
    query = "\n".join([task.field_label, rule["definition"], *examples])
    embedding = models.embedding_model(
        embedding_id,
        task.tenant_id,
        timeout_seconds=min(30, remaining_seconds(deadline)),
    ).embed_query(query)
    if not embedding:
        raise ValueError("Backfill embedding is missing")
    rows = graph.execute_query(
        Query(_CANDIDATES, timeout=min(30, remaining_seconds(deadline))),
        user_id=str(user_id),
        cutoff=task.memory_cutoff.isoformat(),
        embedding=embedding,
        terms=[term.casefold() for term in [task.field_label, *examples] if term.strip()],
    )
    if not rows:
        return []
    prompt = render_backfill_prompt(
        task.scene_name,
        task.field_key,
        task.field_label,
        rule,
        [row["content"] for row in rows],
    )
    llm = models.chat_model(
        llm_id,
        task.tenant_id,
        timeout_seconds=remaining_seconds(deadline),
    )
    response = llm.invoke([{"role": "user", "content": prompt}])
    return parse_backfill_output(
        StructResponse.extract_text(response), task.scene_name, task.field_key, len(rows)
    )
