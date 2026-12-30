import uuid

from modelscope.hub.mcp_api import MCPApi
from sqlalchemy.orm import Session

from app.core.logging_config import get_business_logger
from app.models.mcp_market_config_model import McpMarketConfig
from app.models.user_model import User
from app.repositories import mcp_market_config_repository
from app.schemas.mcp_market_config_schema import (
    McpMarketConfigCreate,
    McpMarketConfigUpdate,
    McpMarketConfigView,
    to_mcp_market_config_view,
)

# Obtain a dedicated logger for business logic
business_logger = get_business_logger()


class McpMarketUpstreamError(RuntimeError):
    """Safe category for ModelScope failures without exposing SDK details."""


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
    except Exception as exc:  # noqa: BLE001 - SDK errors can carry credentials and raw responses.
        business_logger.warning("ModelScope MCP request failed: error_type=%s", type(exc).__name__)
    # Raise outside the handler so request diagnostics cannot traverse the upstream exception.
    raise McpMarketUpstreamError("ModelScope MCP request failed")


def validate_mcp_token(token: str) -> None:
    list_mcp_servers(token, 1, 1, None)


def list_mcp_servers(
    token: str, page: int, pagesize: int, keywords: str | None
) -> tuple[int, list]:
    data = _request_mcp(
        token,
        page={"filter": {}, "page_number": page, "page_size": pagesize, "search": keywords},
    )
    return data.get("total_count", 0), data["mcp_server_list"]


def list_operational_mcp_servers(token: str) -> list:
    return _request_mcp(token)["mcp_server_list"]


def get_mcp_server(token: str, server_id: str) -> dict:
    return _request_mcp(token, server_id=server_id)


def create_mcp_market_config(
        db: Session, mcp_market_config: McpMarketConfigCreate, current_user: User
) -> McpMarketConfig:
    business_logger.info(f"Create a mcp market config base: {mcp_market_config.mcp_market_id}, creator: {current_user.username}")

    try:
        mcp_market_config.tenant_id = current_user.tenant_id
        mcp_market_config.created_by = current_user.id
        business_logger.debug(f"Start creating the mcp market config on mcp_market_id: {mcp_market_config.mcp_market_id}")
        db_mcp_market_config = mcp_market_config_repository.create_mcp_market_config(
            db=db, mcp_market_config=mcp_market_config
        )
        business_logger.info(
            f"The mcp market config has been successfully created: {mcp_market_config.mcp_market_id} (ID: {db_mcp_market_config.id}), creator: {current_user.username}")
        return db_mcp_market_config
    except Exception as e:
        business_logger.error(
            "Failed to create a mcp market config: market_id=%s error_type=%s",
            mcp_market_config.mcp_market_id,
            type(e).__name__,
        )
        raise


def get_mcp_market_config_by_id(db: Session, mcp_market_config_id: uuid.UUID, current_user: User) -> McpMarketConfig | None:
    business_logger.debug(
        f"Query mcp market config based on ID: mcp_market_config_id={mcp_market_config_id}, username: {current_user.username}")

    try:
        mcpMarketConfig = mcp_market_config_repository.get_mcp_market_config_by_id(
            db=db,
            mcp_market_config_id=mcp_market_config_id,
            tenant_id=current_user.tenant_id,
        )
        if mcpMarketConfig:
            business_logger.info(f"mcp market config query successful:  (ID: {mcp_market_config_id})")
        else:
            business_logger.warning(f"mcp market config does not exist: mcp_market_config_id={mcp_market_config_id}")
        return mcpMarketConfig
    except Exception as e:
        business_logger.error(
            "Failed to query the mcp market config: config_id=%s error_type=%s",
            mcp_market_config_id,
            type(e).__name__,
        )
        raise


def get_mcp_market_config_by_mcp_market_id(db: Session, mcp_market_id: uuid.UUID, current_user: User) -> McpMarketConfig | None:
    business_logger.debug(
        f"Query mcp market config based on mcp_market_id: {mcp_market_id}, username: {current_user.username}")

    try:
        mcpMarketConfig = mcp_market_config_repository.get_mcp_market_config_by_mcp_market_id(db=db, mcp_market_id=mcp_market_id, tenant_id=current_user.tenant_id)
        if mcpMarketConfig:
            business_logger.info(f"mcp market config query successful:  (mcp_market_id: {mcp_market_id})")
        else:
            business_logger.warning(f"mcp market config does not exist: mcp_market_id={mcp_market_id}")
        return mcpMarketConfig
    except Exception as e:
        business_logger.error(
            "Failed to query the mcp market config: market_id=%s error_type=%s",
            mcp_market_id,
            type(e).__name__,
        )
        raise


def update_mcp_market_config(
    db: Session, config: McpMarketConfig, data: McpMarketConfigUpdate, current_user: User
) -> McpMarketConfigView | None:
    if config.tenant_id != current_user.tenant_id:
        return None
    changes = data.changes(config)
    if not changes:
        return to_mcp_market_config_view(config)
    if data.token and data.token.strip():
        validate_mcp_token(data.token.strip())

    config_id = config.id
    try:
        updated = mcp_market_config_repository.update_mcp_market_config_by_id(
            db, config_id, current_user.tenant_id, changes
        )
        if updated is None:
            db.rollback()
            return None
        view = to_mcp_market_config_view(updated)
        db.commit()
    except Exception:
        db.rollback()
        raise
    business_logger.info("MCP config updated: config_id=%s fields=%s", config_id, sorted(changes))
    return view


def delete_mcp_market_config_by_id(db: Session, mcp_market_config_id: uuid.UUID, current_user: User) -> int:
    try:
        deleted = mcp_market_config_repository.delete_mcp_market_config_by_id(
            db=db,
            mcp_market_config_id=mcp_market_config_id,
            tenant_id=current_user.tenant_id,
        )
        business_logger.info("MCP config delete: config_id=%s rows=%s", mcp_market_config_id, deleted)
        return deleted
    except Exception as e:
        business_logger.error(
            "Failed to delete mcp market config: config_id=%s error_type=%s",
            mcp_market_config_id,
            type(e).__name__,
        )
        raise
