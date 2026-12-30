"""Synchronous client for the three service-only Enterprise endpoints."""

from typing import Any

from src.application.ports.ai_personality import CandidatePage, Evidence, SourceChanged, StaleBatch
from src.infrastructure.memory_enterprise import MemoryEnterpriseManager

_PATH = "/internal/v1/memory/ai-personality"


class EnterprisePersonality:
    def __init__(self, manager: MemoryEnterpriseManager) -> None:
        self._manager = manager

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = self._manager.client().request(
            method, _PATH + path, headers=self._manager.service_headers(), **kwargs
        )
        if response.status_code == 409:
            reason = response.json().get("error")
            if reason == "source_changed":
                raise SourceChanged
            if reason == "stale_batch":
                raise StaleBatch
        response.raise_for_status()
        body = response.json()
        if body["code"] != 0:
            raise RuntimeError(f"Enterprise personality {path} failed: {body['code']}")
        return body["data"]

    def candidates(self, after_id: str | None, limit: int) -> CandidatePage:
        params: dict[str, str | int] = {"limit": limit}
        if after_id:
            params["after_id"] = after_id
        return CandidatePage.model_validate(self._request("GET", "/candidates", params=params))

    def evidence(self, user: str, workspace: str, version: str | None) -> Evidence:
        payload = {
            "end_user_id": user,
            "workspace_id": workspace,
            "expected_source_version": version,
        }
        return Evidence.model_validate(self._request("POST", "/evidence", json=payload))

    def publish(self, batch: dict[str, Any], *, allow_repeat: bool) -> None:
        self._request("POST", "/publish", params={"allow_repeat": allow_repeat}, json=batch)
