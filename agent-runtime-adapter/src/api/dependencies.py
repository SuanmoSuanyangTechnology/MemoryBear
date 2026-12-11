"""FastAPI dependency helpers."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from ..errors import BizCode, BusinessException
from ..runtime import ProcessRuntime
from ..services.session_service import Principal


def get_runtime(request: Request) -> ProcessRuntime:
    runtime = getattr(request.app.state, "runtime", None)
    if not isinstance(runtime, ProcessRuntime):
        raise RuntimeError("process runtime is not initialized")
    return runtime


def get_principal(request: Request) -> Principal:
    principal = getattr(request.state, "principal", None)
    if not isinstance(principal, Principal):
        raise BusinessException("missing principal", BizCode.UNAUTHORIZED)
    return principal


PrincipalDep = Annotated[Principal, Depends(get_principal)]
RuntimeDep = Annotated[ProcessRuntime, Depends(get_runtime)]

__all__ = ["PrincipalDep", "RuntimeDep", "get_principal", "get_runtime"]
