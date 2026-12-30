import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.core.logging_config import get_api_logger
from app.core.response_utils import success
from app.db import get_db
from app.dependencies import get_current_user
from app.models.user_model import User
from app.schemas.mcp_market_config_schema import (
    McpMarketConfigCreate,
    McpMarketConfigCreateResponse,
    McpMarketConfigResponse,
    McpMarketConfigUpdate,
    to_mcp_market_config_view,
)
from app.schemas.response_schema import ApiResponse
from app.services import mcp_market_config_service, mcp_market_service
from app.services.mcp_market_config_service import McpMarketUpstreamError

# Obtain a dedicated API logger
api_logger = get_api_logger()


def _upstream_failure(operation: str, exc: Exception) -> HTTPException:
    api_logger.warning("MCP upstream operation failed: operation=%s error_type=%s", operation, type(exc).__name__)
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=f"Unable to complete MCP {operation}",
    )


router = APIRouter(
    prefix="/mcp_market_configs",
    tags=["mcp_market_configs"],
    dependencies=[Depends(get_current_user)]  # Apply auth to all routes in this controller
)


@router.get("/mcp_servers", response_model=ApiResponse)
async def get_mcp_servers(
        mcp_market_config_id: uuid.UUID,
        page: int = Query(1, gt=0),  # Default: 1, which must be greater than 0
        pagesize: int = Query(20, gt=0, le=100),  # Default: 20 items per page, maximum: 100 items
        keywords: Optional[str] = Query(None, description="Search keywords (Optional search query string,e.g. Chinese service name, English service name, author/owner username)"),
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    """
    Query the mcp servers list in pages
    - Support keyword search for name,author,owner
    - Return paging metadata + mcp server list
    """
    api_logger.info(
        f"Query mcp server list: tenant_id={current_user.tenant_id}, page={page}, pagesize={pagesize}, keywords={keywords}, username: {current_user.username}")

    # 1. parameter validation
    if page < 1 or pagesize < 1:
        api_logger.warning(f"Error in paging parameters: page={page}, pagesize={pagesize}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The paging parameter must be greater than 0"
        )
    if page * pagesize > 100:
        api_logger.warning(f"Paging parameters exceed ModelScope limit: page={page}, pagesize={pagesize}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"The maximum number of MCP services can view is 100. Please visit the ModelScope MCP Plaza."
        )

    # 2. Query mcp market config information from the database
    api_logger.debug(f"Query mcp market config: {mcp_market_config_id}")
    db_mcp_market_config = mcp_market_config_service.get_mcp_market_config_by_id(db,
                                                                                 mcp_market_config_id=mcp_market_config_id,
                                                                                 current_user=current_user)
    if not db_mcp_market_config:
        api_logger.warning(
            f"The mcp market config does not exist or access is denied: mcp_market_config_id={mcp_market_config_id}")
        return success(msg='The mcp market config does not exist or access is denied')

    # 3. Execute paged query
    token = db_mcp_market_config.token
    if not token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="MCP market config token is not configured"
        )
    try:
        total, mcp_server_list = mcp_market_config_service.list_mcp_servers(
            token, page, pagesize, keywords
        )
    except McpMarketUpstreamError as exc:
        raise _upstream_failure("server list", exc) from None
    # items = [{
    #     'name': item.get('name', ''),
    #     'id': item.get('id', ''),
    #     'description': item.get('description', '')
    # } for item in mcp_server_list]

    # 4. Return structured response
    result = {
        "items": mcp_server_list,
        "page": {
            "page": page,
            "pagesize": pagesize,
            "total": total,
            "hasnext": True if page * pagesize < total else False
        }
    }
    # 5. Update mck_market.mcp_count
    db_mcp_market = mcp_market_service.get_mcp_market_by_id(db, mcp_market_id=db_mcp_market_config.mcp_market_id, current_user=current_user)
    if not db_mcp_market:
        api_logger.warning(f"The mcp market does not exist or access is denied: mcp_market_id={db_mcp_market_config.mcp_market_id}")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The mcp market does not exist or access is denied"
        )
    db_mcp_market.mcp_count = total
    db.commit()
    db.refresh(db_mcp_market)
    return success(data=result, msg="Query of mcp servers list successful")


@router.get("/operational_mcp_servers", response_model=ApiResponse)
async def get_operational_mcp_servers(
        mcp_market_config_id: uuid.UUID,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    """
    Query the operational mcp servers list in pages
    - Support keyword search for name,author,owner
    - Return paging metadata + operational mcp server list
    """
    api_logger.info(
        f"Query operational mcp server list: tenant_id={current_user.tenant_id}, username: {current_user.username}")

    # 1. Query mcp market config information from the database
    api_logger.debug(f"Query mcp market config: {mcp_market_config_id}")
    db_mcp_market_config = mcp_market_config_service.get_mcp_market_config_by_id(db,
                                                                                 mcp_market_config_id=mcp_market_config_id,
                                                                                 current_user=current_user)
    if not db_mcp_market_config:
        api_logger.warning(
            f"The mcp market config does not exist or access is denied: mcp_market_config_id={mcp_market_config_id}")
        return success(msg='The mcp market config does not exist or access is denied')

    # 2. Execute paged query
    token = db_mcp_market_config.token
    if not token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="MCP market config token is not configured"
        )
    try:
        mcp_server_list = mcp_market_config_service.list_operational_mcp_servers(token)
    except McpMarketUpstreamError as exc:
        raise _upstream_failure("operational server list", exc) from None
    # items = [{
    #     'name': item.get('name', ''),
    #     'id': item.get('id', ''),
    #     'description': item.get('description', '')
    # } for item in mcp_server_list]

    # 3. Return structured response
    return success(data=mcp_server_list, msg="Query of operational mcp servers list successful")


@router.get("/mcp_server", response_model=ApiResponse)
async def get_mcp_server(
        mcp_market_config_id: uuid.UUID,
        server_id: str,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    """
    Get detailed information for a specific MCP Server
    """
    api_logger.info(
        f"Query mcp server: tenant_id={current_user.tenant_id}, mcp_market_config_id={mcp_market_config_id}, server_id={server_id}, username: {current_user.username}")

    # 1. Query mcp market config information from the database
    api_logger.debug(f"Query mcp market config: {mcp_market_config_id}")
    db_mcp_market_config = mcp_market_config_service.get_mcp_market_config_by_id(db,
                                                                                 mcp_market_config_id=mcp_market_config_id,
                                                                                 current_user=current_user)
    if not db_mcp_market_config:
        api_logger.warning(
            f"The mcp market config does not exist or access is denied: mcp_market_config_id={mcp_market_config_id}")
        return success(msg='The mcp market config does not exist or access is denied')

    # 2. Get detailed information for a specific MCP Server
    token = db_mcp_market_config.token
    if not token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="MCP market config token is not configured"
        )
    try:
        result = mcp_market_config_service.get_mcp_server(token, server_id)
    except McpMarketUpstreamError as exc:
        raise _upstream_failure("server detail", exc) from None
    return success(data=result, msg="Query of mcp servers list successful")


@router.post("/mcp_market_config", response_model=McpMarketConfigCreateResponse)
async def create_mcp_market_config(
        create_data: McpMarketConfigCreate,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    """
    create mcp market config
    """
    api_logger.info(
        f"Request to create a mcp market config: mcp_market_id={create_data.mcp_market_id}, tenant_id={current_user.tenant_id}, username: {current_user.username}")

    try:
        api_logger.debug(f"Start creating the mcp market config: {create_data.mcp_market_id}")
        # 1. Validate token can access ModelScope MCP market
        if not create_data.token.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Token is required to access ModelScope MCP market"
            )
        create_data.token = create_data.token.strip()
        try:
            mcp_market_config_service.validate_mcp_token(create_data.token)
        except McpMarketUpstreamError as exc:
            api_logger.warning(
                "Token validation failed for ModelScope MCP market: error_type=%s",
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Unable to access ModelScope MCP market with the provided token",
            ) from None
        # 2. Check if the mcp market name already exists
        db_mcp_market_config_exist = mcp_market_config_service.get_mcp_market_config_by_mcp_market_id(db, mcp_market_id=create_data.mcp_market_id, current_user=current_user)
        if db_mcp_market_config_exist:
            api_logger.warning(f"The mcp market id already exists: {create_data.mcp_market_id}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"The mcp market id already exists: {create_data.mcp_market_id}"
            )
        # 2. verify token
        create_data.status = 1
        try:
            mcp_market_config_service.list_mcp_servers(create_data.token, 1, 20, "")
        except McpMarketUpstreamError as exc:
            api_logger.warning(
                "Second MCP probe failed: error_type=%s",
                type(exc).__name__,
            )
            create_data.status = 0
        # 3. create mcp_market_config
        db_mcp_market_config = mcp_market_config_service.create_mcp_market_config(db=db, mcp_market_config=create_data, current_user=current_user)
        api_logger.info(
            f"The mcp market config has been successfully created: (ID: {db_mcp_market_config.id})")
        return success(data=to_mcp_market_config_view(db_mcp_market_config),
                       msg="The mcp market config has been successfully created")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - SQL errors can include the submitted token.
        api_logger.error(
            "The creation of the mcp market config failed: market_id=%s error_type=%s",
            create_data.mcp_market_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The mcp market config creation failed",
        ) from None


@router.get("/{mcp_market_config_id}", response_model=McpMarketConfigResponse)
async def get_mcp_market_config(
        mcp_market_config_id: uuid.UUID,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    """
    Retrieve mcp market config information based on mcp_market_config_id
    """
    api_logger.info(
        f"Obtain details of the mcp market config: mcp_market_config_id={mcp_market_config_id}, username: {current_user.username}")

    try:
        # 1. Query mcp market config information from the database
        api_logger.debug(f"Query mcp market config: {mcp_market_config_id}")
        db_mcp_market_config = mcp_market_config_service.get_mcp_market_config_by_id(db, mcp_market_config_id=mcp_market_config_id, current_user=current_user)
        if not db_mcp_market_config:
            api_logger.warning(f"The mcp market config does not exist or access is denied: mcp_market_config_id={mcp_market_config_id}")
            return success(msg='The mcp market config does not exist or access is denied')

        api_logger.info(f"mcp market config query successful: (ID: {db_mcp_market_config.id})")
        return success(data=to_mcp_market_config_view(db_mcp_market_config),
                       msg="Successfully obtained mcp market config information")
    except HTTPException:
        raise
    except Exception as exc:
        api_logger.error(
            "mcp market config query failed: config_id=%s error_type=%s",
            mcp_market_config_id,
            type(exc).__name__,
        )
        raise


@router.get("/mcp_market_id/{mcp_market_id}", response_model=McpMarketConfigResponse)
async def get_mcp_market_config_by_mcp_market_id(
        mcp_market_id: uuid.UUID,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    """
    Retrieve mcp market config information based on mcp_market_id
    """
    api_logger.info(
        f"Request to create a mcp market config: mcp_market_id={mcp_market_id}, tenant_id={current_user.tenant_id}, username: {current_user.username}")

    try:
        # 1. Query mcp market config information from the database
        api_logger.debug(f"Query mcp market config: mcp_market_id={mcp_market_id}")
        db_mcp_market_config = mcp_market_config_service.get_mcp_market_config_by_mcp_market_id(db, mcp_market_id=mcp_market_id, current_user=current_user)
        if not db_mcp_market_config:
            api_logger.warning(f"The mcp market config does not exist or access is denied: mcp_market_id={mcp_market_id}")
            return success(msg='The mcp market config does not exist or access is denied')

        api_logger.info(f"mcp market config query successful: (ID: {db_mcp_market_config.id})")
        return success(data=to_mcp_market_config_view(db_mcp_market_config),
                       msg="Successfully obtained mcp market config information")
    except HTTPException:
        raise
    except Exception as exc:
        api_logger.error(
            "mcp market config query failed: market_id=%s error_type=%s",
            mcp_market_id,
            type(exc).__name__,
        )
        raise


@router.put("/{mcp_market_config_id}", response_model=McpMarketConfigResponse)
async def update_mcp_market_config(
        mcp_market_config_id: uuid.UUID,
        update_data: McpMarketConfigUpdate,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    # 1. Check if the mcp market config exists
    api_logger.debug(f"Query the mcp market config to be updated: {mcp_market_config_id}")
    db_mcp_market_config = mcp_market_config_service.get_mcp_market_config_by_id(db, mcp_market_config_id=mcp_market_config_id, current_user=current_user)

    if not db_mcp_market_config:
        api_logger.warning(
            f"The mcp market config does not exist or you do not have permission to access it: mcp_market_config_id={mcp_market_config_id}")
        return success(msg='The mcp market config does not exist or access is denied')

    try:
        view = mcp_market_config_service.update_mcp_market_config(
            db, db_mcp_market_config, update_data, current_user
        )
    except McpMarketUpstreamError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unable to access ModelScope MCP market with the provided token",
        ) from None
    except Exception as exc:  # noqa: BLE001 - SQL errors can include the replacement token.
        api_logger.error(
            "MCP config update failed: config_id=%s error_type=%s",
            mcp_market_config_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The mcp market config update failed",
        ) from None
    if view is None:
        return success(msg="The mcp market config does not exist or access is denied")
    return success(data=view, msg="The mcp market config information updated successfully")


@router.delete("/{mcp_market_config_id}", response_model=ApiResponse)
async def delete_mcp_market_config(
        mcp_market_config_id: uuid.UUID,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user)
):
    """
    delete mcp market config
    """
    api_logger.info(f"Request to delete mcp market config: mcp_market_config_id={mcp_market_config_id}, username: {current_user.username}")

    try:
        # 1. Check whether the mcp market config exists
        api_logger.debug(f"Check whether the mcp market config exists: {mcp_market_config_id}")
        db_mcp_market_config = mcp_market_config_service.get_mcp_market_config_by_id(db, mcp_market_config_id=mcp_market_config_id, current_user=current_user)

        if not db_mcp_market_config:
            api_logger.warning(
                f"The mcp market config does not exist or you do not have permission to access it: mcp_market_config_id={mcp_market_config_id}")
            return success(msg='The mcp market config does not exist or access is denied')

        # 2. Deleting mcp market config
        if mcp_market_config_service.delete_mcp_market_config_by_id(
            db,
            mcp_market_config_id=mcp_market_config_id,
            current_user=current_user,
        ) != 1:
            return success(msg='The mcp market config does not exist or access is denied')
        api_logger.info(f"The mcp market config has been successfully deleted: (ID: {mcp_market_config_id})")
        return success(msg="The mcp market config has been successfully deleted")
    except Exception as exc:
        api_logger.error(
            "Failed to delete MCP market config: config_id=%s error_type=%s",
            mcp_market_config_id,
            type(exc).__name__,
        )
        raise
