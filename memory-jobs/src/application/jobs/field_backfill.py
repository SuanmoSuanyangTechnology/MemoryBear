"""Keyword-only job handlers. Celery registration and dependencies live in the host."""

# 任务入口：接收并校验 Celery 派发、单用户执行消息，将其交给应用层业务流程。

from collections.abc import Callable, Mapping
from typing import Any
from uuid import UUID

from src.application.jobs.payload import required_text
from src.application.ports.jobs import JobSpec, ResourceClass
from src.application.shared.background import BackgroundWorkResult


class FieldBackfillDispatchJob:
    spec = JobSpec(ResourceClass.BULK, acks_late=False, store_result=False)

    @staticmethod
    def bind_payload() -> dict[str, Any]:
        return {}

    def __init__(self, dispatch: Callable[[], None]):
        self._dispatch = dispatch

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> BackgroundWorkResult:
        if payload:
            raise ValueError("Backfill dispatch accepts no arguments")
        self._dispatch()
        return BackgroundWorkResult("SUCCESS", {})


class FieldBackfillExecuteJob:
    # 业务重试由 Redis 的用户项租约和失败次数管理，避免另开一层 Celery 重试。
    spec = JobSpec(ResourceClass.LLM_BOUND, store_result=False)

    @staticmethod
    def bind_payload(*, run_id: str, end_user_id: str, inflight_token: str) -> dict[str, Any]:
        return {"run_id": run_id, "end_user_id": end_user_id, "inflight_token": inflight_token}

    def __init__(self, execute: Callable[[str, str, str], str]):
        self._execute = execute

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> BackgroundWorkResult:
        rid = UUID(required_text(payload, "run_id")).hex
        user = str(UUID(required_text(payload, "end_user_id")))
        token = required_text(payload, "inflight_token")
        # attempt_token 标识本次投递，只有 Redis 预占时生成的令牌才能授权写回。
        return BackgroundWorkResult(self._execute(rid, user, token), {})
