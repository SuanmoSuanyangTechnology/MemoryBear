"""Admit a unit whose work task belongs to another service.

The fallback write sweep publishes the API's own
``app.core.memory.agent.write_message`` task: the pipeline still runs on the
API's worker, only the admission moved here. Two details matter:

* the request names its queue. The admission dispatcher otherwise routes by
  the shared ``TASK_ROUTES`` table, which does not know the API's task, and a
  message carrying a queue is published without the extra
  ``_admission_msg_id`` kwarg (the API's fixed task signature would reject it);
* the completion of such a unit is finalized from the Celery result backend by
  the recovery sweep, because the API task cannot publish a completion advance.

The unit key is ``task_name:user_id``, the same one memory-profile's write
faces use, so a flush-originated write and a profile-originated write for one
end user share a single serialization unit.

Completion of such a unit is finalized from the Celery result backend by the
recovery sweep, so the API worker's result backend must be the same Redis
instance/DB as this service's ``CELERY_RESULT_BACKEND``: the API stores the
result (``task_ignore_result=False``) under ``celery-task-meta-<task_id>``.
Without that shared backend the attempt is only released by the recovery
timeout, and the unit's next message waits that long.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping
from typing import Any

from redis.exceptions import RedisError
from task_bridge import mem_admission

from src.application.ports.flush import GraphWriteRejected, GraphWriteSubmitter
from src.infrastructure.admission.celery_dispatcher import CeleryJobDispatcher

logger = logging.getLogger(__name__)


class ApiWriteAdmitter(GraphWriteSubmitter):
    """Admit one foreign work task through the shared dispatch admission."""

    def __init__(
        self,
        *,
        client_provider: Callable[[], Any],
        dispatcher: CeleryJobDispatcher,
        max_queue_len: int = mem_admission.DEFAULT_MAX_QUEUE_LEN,
    ) -> None:
        self._client_provider = client_provider
        self._dispatcher = dispatcher
        self._max_queue_len = max_queue_len

    def submit(
        self,
        task_name: str,
        *,
        user_id: str,
        params: Mapping[str, Any],
        queue: str,
        priority: int,
        qps: float = 0.0,
    ) -> str:
        request = mem_admission.AdmissionRequest(
            task_name=task_name,
            user_id=user_id,
            params=dict(params),
            priority=int(priority),
            max_queue_len=self._max_queue_len,
            qps=_finite_qps(qps),
            queue=queue,
        )
        try:
            outcome = mem_admission.admit(self._client_provider(), request)
        except mem_admission.AdmissionRejected as exc:
            # A full backlog or the tenant's write QPS is an expected gate, not
            # a transport failure: the application decides to stop the
            # conversation and retry the unreached groups on the next sweep.
            raise GraphWriteRejected(str(exc)) from exc
        except (TypeError, ValueError) as exc:
            # The Lua script returns an integer by contract, but the parse runs
            # *after* the script executed: the message may already be queued.
            # Treat it as ambiguous so the caller keeps the cursor claim.
            logger.error(
                "admission returned an unusable result; request may be queued "
                "task=%s user=%s",
                task_name,
                user_id,
                exc_info=True,
            )
            raise GraphWriteRejected(
                f"admission request invalid: {exc}", definitive=False
            ) from exc
        except RedisError as exc:
            # The coordination store being unreachable is temporary; group it
            # with the rejection semantics so the sweep backs off instead of
            # counting the conversation as failed. The result is not
            # definitive: a command timeout may mean the script ran and the
            # reply was lost, so the caller must not roll the cursor back.
            raise GraphWriteRejected(
                f"admission store unavailable: {exc}", definitive=False
            ) from exc
        if outcome == mem_admission.AdmissionOutcome.ADMITTED_READY:
            # The unit was idle and this admission armed it; one wake per
            # arming (the contract guarantees only one producer sees READY).
            try:
                self._dispatcher.wake(request.unit_key)
            except Exception:  # noqa: BLE001 - the recovery sweep re-arms the unit
                logger.error(
                    "admission wake failed; the recovery sweep will re-arm it: "
                    "unit=%s",
                    request.unit_key,
                    exc_info=True,
                )
        return request.msg_id


def _finite_qps(value: float) -> float:
    """Clamp an unusable rate to the contract's "unlimited" value.

    ``mem_admission`` serializes the rate with ``str(float(qps))`` and hands it
    to the Lua gate, where ``nan``/``inf`` would silently disable the window.
    Callers resolve the rate themselves (the quota resolver already filters
    non-finite values); this is a last-resort guard at the admission entry.
    """

    try:
        rate = float(value)
    except (TypeError, ValueError):
        logger.warning(
            "admission qps %r is not numeric; treating it as unlimited", value
        )
        return 0.0
    if not math.isfinite(rate) or rate < 0:
        logger.warning(
            "admission qps %r is not a finite non-negative rate; "
            "treating it as unlimited",
            value,
        )
        return 0.0
    return rate


__all__ = ["ApiWriteAdmitter"]