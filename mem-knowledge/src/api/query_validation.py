"""Validate legacy list filters that otherwise fail in the database layer."""

from typing import Any
from uuid import UUID

from error_core.knowledge import validation_diagnostic
from pydantic import ValidationError, ValidatorFunctionWrapHandler
from sqlalchemy import JSON
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ColumnProperty, InstrumentedAttribute
from sqlalchemy.sql import Select

from ..errors import KnowledgeError


def localized_query_validation(
    value: Any, handler: ValidatorFunctionWrapHandler, *, field: str | None = None,
) -> Any:
    try:
        return handler(value)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_context=False)
        if field is not None:
            for error in errors:
                error["loc"] = ("query", field, *error["loc"])
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR", status_code=422, diagnostic=validation_diagnostic(errors),
        ) from exc


def parse_uuid_filter(value: str | None, *, field: str) -> list[UUID] | None:
    if not value:
        return None
    try:
        ids = []
        for item in value.split(","):
            # Keep the accepted shape of the PostgreSQL asyncpg UUID encoder.
            if not 32 <= len(item) <= 36 or not all(c in "0123456789abcdefABCDEF-" for c in item):
                raise ValueError("invalid UUID")
            ids.append(UUID(item))
        return ids
    except ValueError as exc:
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR", diagnostic=f"query.{field}: invalid UUID list"
        ) from exc


async def execute_list_page(
    db: AsyncSession,
    stmt: Select,
    model: type,
    *,
    orderby: str | None,
    desc: bool,
    tie_breaker: InstrumentedAttribute | None = None,
):
    # Unknown names historically mean no explicit sort.
    attribute = getattr(model, orderby, None) if orderby else None
    if attribute is not None:
        if not isinstance(attribute, InstrumentedAttribute) or not isinstance(
            attribute.property, ColumnProperty
        ):
            raise KnowledgeError.from_code(
                "KB_VALIDATION_ERROR", diagnostic="query.orderby: field cannot be sorted"
            )
        stmt = stmt.order_by(attribute.desc() if desc else attribute.asc())
    if tie_breaker is not None:
        stmt = stmt.order_by(tie_breaker.desc() if desc else tie_breaker.asc())

    try:
        return await db.execute(stmt)
    except DBAPIError as exc:
        # Some legacy databases use JSONB even when the ORM declares JSON.
        # Only translate PostgreSQL's actual refusal to order plain JSON.
        cause = exc.orig
        if (
            attribute is not None
            and isinstance(attribute.type, JSON)
            and not isinstance(attribute.type, JSONB)
            and getattr(cause, "sqlstate", None) == "42883"
            and "could not identify an ordering operator for type json" in str(cause)
        ):
            raise KnowledgeError.from_code(
                "KB_VALIDATION_ERROR", diagnostic="query.orderby: field cannot be sorted"
            ) from exc
        raise
