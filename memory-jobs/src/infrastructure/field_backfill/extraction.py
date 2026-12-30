"""Look up historical evidence and extract one field within the worker's time budget."""

# 业务抽取：从 Neo4j 召回截止时间前的用户有效记忆，并调用模型提取目标字段事实。

from time import monotonic
from uuid import UUID

from src.application.ports.field_backfill import BackfillTask
from src.infrastructure.field_backfill.output import parse_backfill_output
from src.infrastructure.model_service import ModelServiceManager, StructResponse
from src.infrastructure.neo4j import Neo4jManager
from src.infrastructure.persistence.neo4j.profile_source_reader import Neo4jProfileSourceReader
from src.prompts.renderers import render_backfill_prompt


def remaining_seconds(deadline: float) -> float:
    # threads 池不强制终止 Celery 超时任务，各下游调用共用本次领取的预算。
    remaining = deadline - monotonic()
    if remaining < 1:
        raise TimeoutError("backfill attempt expired")
    return remaining


def extract_facts(
    models: ModelServiceManager,
    graph: Neo4jManager,
    task: BackfillTask,
    user_id: UUID,
    llm_id: UUID,
    embedding_id: UUID,
    deadline: float,
) -> list[str]:
    rule = task.target_rule
    if rule is None:
        raise ValueError("Missing backfill rule")
    examples = rule.get("query_examples") or rule.get("include_examples") or []
    query = "\n".join([task.field_label, rule["definition"], *examples])
    embedding = models.embedding_model(
        embedding_id,
        task.tenant_id,
        timeout_seconds=min(30, remaining_seconds(deadline)),
    ).embed_query(query)
    if not embedding:
        raise ValueError("Backfill embedding is missing")
    candidates = Neo4jProfileSourceReader(graph).backfill_candidates(
        user_id=str(user_id),
        cutoff=task.memory_cutoff.isoformat(),
        embedding=embedding,
        terms=[term.casefold() for term in [task.field_label, *examples] if term.strip()],
        timeout=min(30, remaining_seconds(deadline)),
    )
    if not candidates:
        return []
    prompt = render_backfill_prompt(
        task.scene_name,
        task.field_key,
        task.field_label,
        rule,
        candidates,
    )
    llm = models.chat_model(
        llm_id,
        task.tenant_id,
        timeout_seconds=remaining_seconds(deadline),
    )
    response = llm.invoke([{"role": "user", "content": prompt}])
    return parse_backfill_output(
        StructResponse.extract_text(response), task.scene_name, task.field_key, len(candidates)
    )
