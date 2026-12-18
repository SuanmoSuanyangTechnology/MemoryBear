"""Lifecycle for background emotion-detection tasks."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

_Result = TypeVar("_Result")


def start_emotion_task(coro: Coroutine[Any, Any, _Result]) -> asyncio.Task[_Result]:
    """Create a detection task scoped to the request task that starts it.

    The task's outcome is always retrieved, so a failed detection that nobody
    awaits cannot surface as ``Task exception was never retrieved``; awaiting
    it still raises. When the owning task ends first, the pending detection is
    cancelled, and once the detection completes the owner hook is removed.
    """
    task = asyncio.create_task(coro)
    task.add_done_callback(_retrieve_outcome)
    owner = asyncio.current_task()
    if owner is not None and owner is not task:

        def cancel_on_owner_done(_owner: asyncio.Future[Any]) -> None:
            if not task.done():
                task.cancel()

        def detach_from_owner(_task: asyncio.Future[Any]) -> None:
            owner.remove_done_callback(cancel_on_owner_done)

        owner.add_done_callback(cancel_on_owner_done)
        task.add_done_callback(detach_from_owner)
    return task


def _retrieve_outcome(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        task.exception()
