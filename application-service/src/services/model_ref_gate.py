"""Model reference gate (availability semantics of the host
``ModelConfigService`` / ``ModelApiKeyService``).

Consumed by the publish / rollback activation points and by the multi-agent
publish completeness check. The model tables are host-owned: every read goes
through the cross-domain read exit.
"""

from __future__ import annotations

import uuid
from typing import Any, NoReturn

from sqlalchemy import Row
from sqlalchemy.orm import Session

from ..errors import BizCode, BusinessException
from ..repositories import cross_domain_read
from ..utils.model_config_refs import iter_model_refs


def assert_refs_publishable(db: Session, config_ids: list) -> None:
    """Publish gate: referenced model configs must be enabled and their base
    model not deprecated.

    Single batched query (no N+1); all violations are aggregated into one
    raise, with deprecated reported before disabled. Missing reference rows
    (hard-deleted / invalid ids) are not blocked here and surface as runtime
    errors instead.
    """
    ids = list(dict.fromkeys(config_ids))
    if not ids:
        return
    rows = cross_domain_read.get_publishable_ref_rows(db, ids)
    deprecated = [row.name for row in rows if row.is_deprecated]
    disabled = [row.name for row in rows if not row.is_active]
    if deprecated:
        raise BusinessException(
            f"以下模型已下线，请更换后再发布：{'、'.join(deprecated)}",
            BizCode.MODEL_DEPRECATED,
        )
    if disabled:
        raise BusinessException(
            f"以下模型已禁用，请更换后再发布：{'、'.join(disabled)}",
            BizCode.INVALID_PARAMETER,
        )


def resolve_invoke_ref(db: Session, model_config_id, tenant_id=None) -> Row | None:
    """Runtime invoke reference (no decryption): only "config exists and is
    active" counts (host ``ModelApiKeyService.resolve_invoke_ref``; callers only
    branch on None / non-None, so this port returns the model config row
    directly)."""

    row = cross_domain_read.get_model_config_row(db, model_config_id, tenant_id=tenant_id)
    if not row or not row.is_active:
        return None
    return row


# Node types whose ``config`` actually drives a model at runtime; only these are
# scanned so a user-supplied ``model_id`` inside, say, an assigner payload is not
# mistaken for a model reference.
WORKFLOW_MODEL_NODE_TYPES = frozenset({
    "llm",
    "agent",
    "knowledge-retrieval",
    "question-classifier",
    "parameter-extractor",
})


def _node_label(node: dict[str, Any], index: int) -> str:
    name = node.get("name") or node.get("id")
    return f"节点「{name}」" if name else f"节点 #{index}"


def assert_workflow_model_refs(
    db: Session | None,
    nodes: list[dict[str, Any]] | None,
    tenant_id=None,
) -> None:
    """Reject a workflow write whose node model reference is unusable.

    The node ``config`` is a free-form dict, so a bad value (a display name, a
    base-model id, a deleted config id) was stored and published untouched and
    only surfaced when the node executed — as "node X is missing model_id".
    Malformed values are reported with their JSON path; when a session is given,
    ids that do not resolve to an active model config of the tenant are reported
    too. Every offender is collected into one raise so the user fixes all of them
    in a single pass.

    ``db=None`` runs the format check only (publish/rollback paths keep their
    existing "missing row is not blocked" semantics).
    """

    malformed: list[str] = []
    unresolved: list[str] = []
    for index, node in enumerate(nodes or []):
        if not isinstance(node, dict) or node.get("type") not in WORKFLOW_MODEL_NODE_TYPES:
            continue
        label = _node_label(node, index)
        for path, raw in iter_model_refs(node.get("config")):
            where = f"{label} 的 {path} 取值为 {raw!r}"
            try:
                parsed = uuid.UUID(str(raw))
            except (TypeError, ValueError):
                malformed.append(where)
                continue
            if db is None:
                continue
            if resolve_invoke_ref(db, parsed, tenant_id=tenant_id) is None:
                unresolved.append(where)

    if malformed:
        raise BusinessException(
            "工作流节点的模型引用不是合法的模型配置 ID（应填模型配置的 id，"
            "不是模型名称或底层 model_id）：" + "；".join(malformed),
            BizCode.INVALID_PARAMETER,
        )
    if unresolved:
        raise BusinessException(
            "工作流节点引用的模型配置不存在或未启用，请重新选择模型：" + "；".join(unresolved),
            BizCode.MODEL_NOT_FOUND,
        )


def raise_model_unavailable(db: Session, model_config_id, tenant_id=None) -> NoReturn:
    """Fill in full error semantics when credentials cannot be resolved: model
    missing, deprecated, disabled, or lacking an API key.
    """

    row = cross_domain_read.get_model_config_row(db, model_config_id, tenant_id=tenant_id)
    if not row:
        raise BusinessException("模型配置不存在", BizCode.MODEL_NOT_FOUND)
    if row.is_deprecated:
        raise BusinessException(
            f"模型 '{row.name}' 已弃用，请在模型配置中更换为其他模型",
            BizCode.MODEL_DEPRECATED,
        )
    _raise_no_credential_error(row)


def _raise_no_credential_error(row: Row) -> NoReturn:
    if not row.is_active:
        raise BusinessException(
            "当前模型未启用，请在模型配置中确认 API Key 和 URL 已配置后启用模型",
            BizCode.MODEL_CONFIG_INVALID,
        )
    raise BusinessException("模型配置缺少 API Key", BizCode.INVALID_PARAMETER)


__all__ = [
    "assert_refs_publishable",
    "assert_workflow_model_refs",
    "raise_model_unavailable",
    "resolve_invoke_ref",
]
