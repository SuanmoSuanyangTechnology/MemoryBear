"""Resolve workspace model references against ``model_configs``.

Workspace rows freeze their model slots as id strings. Every adapter resolves
one the same way: parse the id, load the ``model_configs`` row, then decide
whether it is usable by this workspace (exists, public or same tenant, active).
Each adapter maps the returned problem to its own exception vocabulary.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from sqlalchemy.orm import Session

from src.models import ModelConfig


class ModelRefProblem(StrEnum):
    """Why a frozen workspace model reference cannot be used."""

    MISSING = "missing"
    INVALID = "invalid"
    NOT_FOUND = "not_found"
    OTHER_TENANT = "other_tenant"
    INACTIVE = "inactive"


@dataclass(frozen=True, slots=True)
class ModelRefResult:
    """The parsed reference, its ``model_configs`` row and the blocking problem."""

    model: ModelConfig | None
    model_id: UUID | None
    problem: ModelRefProblem | None

    @property
    def usable(self) -> bool:
        return self.model is not None and self.problem is None


def parse_model_id(raw: object) -> tuple[UUID | None, ModelRefProblem | None]:
    """Parse one frozen workspace model reference into a UUID."""

    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, ModelRefProblem.MISSING
    if isinstance(raw, UUID):
        return raw, None
    try:
        return UUID(str(raw).strip()), None
    except (TypeError, ValueError):
        return None, ModelRefProblem.INVALID


def model_problem(
    model: ModelConfig, *, tenant_id: UUID | str | None = None
) -> ModelRefProblem | None:
    """Return why ``model`` cannot serve ``tenant_id``, or ``None`` when usable."""

    if isinstance(tenant_id, str):
        tenant_id = tenant_id.strip() or None
    if tenant_id and not model.is_public and str(model.tenant_id) != str(tenant_id):
        return ModelRefProblem.OTHER_TENANT
    if not model.is_active:
        return ModelRefProblem.INACTIVE
    return None


def resolve_model_ref(
    session: Session,
    raw: object,
    *,
    tenant_id: UUID | str | None = None,
) -> ModelRefResult:
    """Parse ``raw``, load its model row and evaluate workspace usability."""

    model_id, problem = parse_model_id(raw)
    if problem is not None:
        return ModelRefResult(model=None, model_id=model_id, problem=problem)
    model = session.get(ModelConfig, model_id)
    if model is None:
        return ModelRefResult(
            model=None, model_id=model_id, problem=ModelRefProblem.NOT_FOUND
        )
    return ModelRefResult(
        model=model,
        model_id=model_id,
        problem=model_problem(model, tenant_id=tenant_id),
    )


__all__ = [
    "ModelRefProblem",
    "ModelRefResult",
    "model_problem",
    "parse_model_id",
    "resolve_model_ref",
]
