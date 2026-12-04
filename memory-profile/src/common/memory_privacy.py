"""Management-side privacy guard for single-end-user memory reads."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any
from uuid import UUID

from error_core.messages import fallback_message, user_message

from src.common.errors import BizCode
from src.common.responses import error_response, failure
from src.i18n import get_request_language
from src.middleware.auth import SOURCE_INTERNAL
from src.repositories.end_user import EndUserRepository
from src.repositories.end_user_privacy_read import EndUserPrivacyReadRepository


def check_memory_privacy[**P](
    function: Callable[P, Awaitable[Any]] | None = None,
    *,
    resolve_merged: bool = False,
) -> Callable[..., Any]:
    """Block a management read only when its accessible target has privacy enabled.

    Invalid, missing, inactive, or foreign IDs still reach the original endpoint,
    whose established empty-state or error contract must not change here.
    """

    def decorate(endpoint: Callable[P, Awaitable[Any]]):
        signature = inspect.signature(endpoint)

        @wraps(endpoint)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> Any:
            arguments = signature.bind(*args, **kwargs).arguments
            request = arguments["request"]
            context = arguments["context"]
            end_user_id = arguments.get("end_user_id")
            if (
                context.source != SOURCE_INTERNAL
                or context.actor_kind != "actor"
                or end_user_id is None
            ):
                return await endpoint(*args, **kwargs)

            try:
                user_id = UUID(str(end_user_id))
            except (ValueError, AttributeError, TypeError):
                return await endpoint(*args, **kwargs)

            postgres = request.app.state.runtime.postgres
            if resolve_merged:
                resolved = await EndUserRepository(postgres).resolve_user_in_workspace(
                    user_id, context.workspace_id
                )
                if resolved is None:
                    return await endpoint(*args, **kwargs)
                user_id = resolved["id"]

            stored_mode = await EndUserPrivacyReadRepository(postgres).get_privacy_mode(
                tenant_id=context.tenant_id,
                workspace_id=context.workspace_id,
                end_user_id=user_id,
            )
            if stored_mode is not True:
                return await endpoint(*args, **kwargs)
            code = BizCode.MEMORY_PRIVACY_MODE_ENABLED
            language = get_request_language(request)
            return error_response(
                request,
                200,
                failure(code, user_message(code, language) or fallback_message(200, language)),
                error_code=code.name,
            )

        return wrapper

    return decorate if function is None else decorate(function)


__all__ = ["check_memory_privacy"]
