"""Request-scoped ModelScope authentication and safe MCP error translation."""

from __future__ import annotations

import logging
from typing import Any

from modelscope.hub.mcp_api import MCPApi

from ..errors import BizCode, BusinessException

logger = logging.getLogger(__name__)


def _request_mcp(
    token: str, *, page: dict | None = None, server_id: str | None = None
) -> dict:
    # SDK login persists credentials process-wide and its response parser logs raw bodies.
    # Keep the login check and the market request in a single, disposable HTTP session.
    try:
        if not token or not token.strip():
            raise ValueError
        api = MCPApi()
        with api.session as session:
            login = session.post(
                f"{api.endpoint}/api/v1/login",
                json={"AccessToken": token},
                headers=api.builder_headers(api.headers),
                allow_redirects=False,
            )
            if login.status_code != 200 or login.json()["Code"] != 200:
                raise ValueError

            session.cookies.clear()
            headers = api.builder_headers(api.headers)
            headers["Authorization"] = f"Bearer {token}"
            cookies = api.get_cookies(access_token=token, cookies_required=True)
            options = {"headers": headers, "cookies": cookies, "allow_redirects": False}
            if page is not None:
                response = session.put(api.mcp_base_url, json=page, **options)
            elif server_id is None:
                response = session.get(f"{api.mcp_base_url}/operational", **options)
            else:
                if not server_id:
                    raise ValueError
                response = session.get(
                    f"{api.mcp_base_url}/{server_id}",
                    params={"get_operational_url": True},
                    **options,
                )
            if response.status_code != 200:
                raise ValueError
            data = response.json()["data"]
            if server_id is None:
                if data.get("total_count") == 0:
                    data.setdefault("mcp_server_list", [])
                if not isinstance(data["mcp_server_list"], list):
                    raise ValueError
                return data

            return {
                "id": data["id"],
                "name": data.get("name", ""),
                "description": data.get("description", ""),
                "servers": [
                    {"type": item["url"].rsplit("/", 1)[-1], "url": item["url"]}
                    for item in (data.get("operational_urls") or [])
                ],
            }
    except Exception as exc:
        logger.warning("ModelScope MCP request failed: error_type=%s", type(exc).__name__)
    # Raise outside the handler so request diagnostics cannot traverse the upstream exception.
    raise BusinessException("ModelScope MCP request failed", BizCode.SERVICE_UNAVAILABLE)


class ModelscopeMcpClient:
    """ModelScope MCP market operations used by the MCP config service."""

    def list_servers(
        self,
        token: str,
        page: int,
        pagesize: int,
        keywords: str | None,
    ) -> tuple[int, list[dict[str, Any]]]:
        data = _request_mcp(
            token,
            page={"filter": {}, "page_number": page, "page_size": pagesize, "search": keywords},
        )
        return data.get("total_count", 0), data["mcp_server_list"]

    def list_operational_servers(self, token: str) -> list[dict[str, Any]]:
        return _request_mcp(token)["mcp_server_list"]

    def get_server(self, token: str, server_id: str) -> dict[str, Any]:
        return _request_mcp(token, server_id=server_id)

    def validate_token(self, token: str) -> None:
        try:
            self.list_servers(token, 1, 1, None)
        except BusinessException:
            raise BusinessException(
                "Unable to access ModelScope MCP market with the provided token",
                BizCode.INVALID_PARAMETER,
            ) from None
