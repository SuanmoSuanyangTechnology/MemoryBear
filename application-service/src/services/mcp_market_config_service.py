"""MCP market config service (port of the monolith ``mcp_market_config_service``).

Holds the ModelScope probe flow: token validation on create/update, the
tenant-scoped duplicate check, the connectivity probe that decides the stored
``status``, and the ``mcp_count`` write-back of the paged listing.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy.orm import Session

from ..errors import BizCode, BusinessException
from ..integrations.modelscope_mcp import ModelscopeMcpClient
from ..models.mcp_market_config_model import McpMarketConfig
from ..repositories.mcp_market_config_repository import McpMarketConfigRepository
from ..schemas.mcp_market_config_schema import (
    McpMarketConfigCreate,
    McpMarketConfigUpdate,
    McpMarketConfigView,
    to_mcp_market_config_view,
)
from .mcp_market_service import McpMarketService

if TYPE_CHECKING:
    from ..api.dependencies import Principal

logger = logging.getLogger(__name__)

MARKET_NOT_FOUND_MSG = "The mcp market does not exist or access is denied"


class McpMarketConfigService:
    """MCP market config service."""

    def __init__(self, db: Session):
        self.db = db
        self.repo = McpMarketConfigRepository(db)
        self.markets = McpMarketService(db)
        self.client = ModelscopeMcpClient()

    def _tenant_id(self, expected: uuid.UUID | None = None) -> uuid.UUID:
        tenant_id = self.db.info.get("mcp_tenant_id")
        if tenant_id is None or (expected is not None and tenant_id != expected):
            raise BusinessException("MCP tenant context is required", BizCode.UNAUTHORIZED)
        return tenant_id

    def get_config(self, mcp_market_config_id: uuid.UUID) -> McpMarketConfig | None:
        return self.repo.get_by_id(mcp_market_config_id, self._tenant_id())

    def get_config_by_market_id(
        self, mcp_market_id: uuid.UUID, tenant_id: uuid.UUID
    ) -> McpMarketConfig | None:
        return self.repo.get_by_market_id(mcp_market_id, self._tenant_id(tenant_id))

    def create_config(
        self, data: McpMarketConfigCreate, principal: Principal
    ) -> McpMarketConfig:
        """Validate the token, dedupe per tenant, probe connectivity, persist."""

        tenant_id = self._tenant_id(principal.tenant_id)
        if not data.token.strip():
            raise BusinessException(
                "Token is required to access ModelScope MCP market",
                BizCode.INVALID_PARAMETER,
            )
        data.token = data.token.strip()
        self.client.validate_token(data.token)

        if self.repo.get_by_market_id(data.mcp_market_id, tenant_id):
            raise BusinessException(
                f"The mcp market id already exists: {data.mcp_market_id}",
                BizCode.RESOURCE_ALREADY_EXISTS,
            )

        data.status = 1
        try:
            self.client.list_servers(data.token, 1, 20, "")
        except BusinessException as exc:
            logger.warning(
                "Second MCP probe failed, creating config as disconnected: error_type=%s",
                type(exc).__name__,
            )
            data.status = 0

        try:
            config = self.repo.create(data, tenant_id, principal.actor_id)
        except Exception as exc:
            logger.error("MCP config creation failed: error_type=%s", type(exc).__name__)
            raise BusinessException(
                "The mcp market config creation failed", BizCode.INTERNAL_ERROR
            ) from None
        logger.info(
            "The mcp market config has been successfully created: (ID: %s)",
            config.id,
        )
        return config

    def list_market_servers(
        self,
        token: str,
        page: int,
        pagesize: int,
        keywords: str | None,
    ) -> tuple[int, list[dict[str, Any]]]:
        return self.client.list_servers(token, page, pagesize, keywords)

    def list_operational_servers(self, token: str) -> list[dict[str, Any]]:
        return self.client.list_operational_servers(token)

    def get_server(self, token: str, server_id: str) -> dict[str, Any]:
        return self.client.get_server(token, server_id)

    def sync_market_count(self, mcp_market_id: uuid.UUID, total: int) -> None:
        """Write the listing total back to the owning market."""

        market = self.markets.get_market(mcp_market_id)
        if not market:
            raise BusinessException(MARKET_NOT_FOUND_MSG, BizCode.NOT_FOUND)
        market.mcp_count = total
        self.db.commit()
        self.db.refresh(market)

    def update_config(
        self, config: McpMarketConfig, data: McpMarketConfigUpdate
    ) -> McpMarketConfigView | None:
        tenant_id = self._tenant_id()
        if config.tenant_id != tenant_id:
            return None
        changes = data.changes(config)
        if not changes:
            return to_mcp_market_config_view(config)
        if data.token and data.token.strip():
            self.client.validate_token(data.token.strip())

        config_id = config.id
        try:
            updated = self.repo.update_by_id(config_id, tenant_id, changes)
            if updated is None:
                self.db.rollback()
                return None
            view = to_mcp_market_config_view(updated)
            self.db.commit()
        except Exception as exc:
            self.db.rollback()
            logger.error("MCP config update failed: error_type=%s", type(exc).__name__)
            raise BusinessException(
                "The mcp market config update failed", BizCode.INTERNAL_ERROR
            ) from None
        logger.info("MCP config updated: config_id=%s fields=%s", config_id, sorted(changes))
        return view

    def delete_config(self, mcp_market_config_id: uuid.UUID) -> int:
        deleted = self.repo.delete_by_id(mcp_market_config_id, self._tenant_id())
        logger.info("MCP config delete: config_id=%s rows=%s", mcp_market_config_id, deleted)
        return deleted


__all__ = ["McpMarketConfigService"]
