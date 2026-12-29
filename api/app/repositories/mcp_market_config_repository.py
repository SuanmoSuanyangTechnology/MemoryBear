import uuid

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.logging_config import get_db_logger
from app.models.mcp_market_config_model import McpMarketConfig
from app.schemas import mcp_market_config_schema

# Obtain a dedicated logger for the database
db_logger = get_db_logger()


def create_mcp_market_config(db: Session, mcp_market_config: mcp_market_config_schema.McpMarketConfigCreate) -> McpMarketConfig:
    db_logger.debug(f"Create a mcp market config record: mcp_market_id={mcp_market_config.mcp_market_id}")

    try:
        db_mcp_market_config = McpMarketConfig(**mcp_market_config.model_dump())
        db.add(db_mcp_market_config)
        db.commit()
        db_logger.info(f"McpMarketConfig record created successfully: {mcp_market_config.mcp_market_id} (ID: {db_mcp_market_config.id})")
        return db_mcp_market_config
    except Exception as e:
        db_logger.error(
            "Failed to create a mcp market config record: market_id=%s error_type=%s",
            mcp_market_config.mcp_market_id,
            type(e).__name__,
        )
        db.rollback()
        raise


def get_mcp_market_config_by_id(
        db: Session,
        mcp_market_config_id: uuid.UUID,
        tenant_id: uuid.UUID,
) -> McpMarketConfig | None:
    db_logger.debug(f"Query mcp market config based on ID: mcp_market_config_id={mcp_market_config_id}")

    try:
        db_mcp_market_config = db.query(McpMarketConfig).filter(
            McpMarketConfig.id == mcp_market_config_id,
            McpMarketConfig.tenant_id == tenant_id,
        ).first()
        if db_mcp_market_config:
            db_logger.debug(f"McpMarketConfig query successful: (ID: {mcp_market_config_id})")
        else:
            db_logger.debug(f"McpMarketConfig does not exist: mcp_market_config_id={mcp_market_config_id}")
        return db_mcp_market_config
    except Exception as e:
        db_logger.error(
            "Failed to query the mcp market config: config_id=%s error_type=%s",
            mcp_market_config_id,
            type(e).__name__,
        )
        raise


def get_mcp_market_config_by_mcp_market_id(db: Session, mcp_market_id: uuid.UUID, tenant_id: uuid.UUID) -> McpMarketConfig | None:
    db_logger.debug(f"Query mcp market config based on mcp_market_id: {mcp_market_id}")

    try:
        db_mcp_market_config = db.query(McpMarketConfig).filter(McpMarketConfig.mcp_market_id == mcp_market_id, McpMarketConfig.tenant_id == tenant_id).first()
        if db_mcp_market_config:
            db_logger.debug(f"McpMarketConfig query successful: (mcp_market_id: {mcp_market_id})")
        else:
            db_logger.debug(f"McpMarketConfig does not exist: mcp_market_id={mcp_market_id}")
        return db_mcp_market_config
    except Exception as e:
        db_logger.error(
            "Failed to query the mcp market config: market_id=%s error_type=%s",
            mcp_market_id,
            type(e).__name__,
        )
        raise


def update_mcp_market_config_by_id(
    db: Session,
    mcp_market_config_id: uuid.UUID,
    tenant_id: uuid.UUID,
    changes: dict[str, str | int],
) -> McpMarketConfig | None:
    statement = (
        update(McpMarketConfig)
        .where(
            McpMarketConfig.id == mcp_market_config_id,
            McpMarketConfig.tenant_id == tenant_id,
        )
        .values(**changes)
        .returning(McpMarketConfig)
        .execution_options(populate_existing=True)
    )
    return db.scalar(statement)


def delete_mcp_market_config_by_id(
        db: Session,
        mcp_market_config_id: uuid.UUID,
        tenant_id: uuid.UUID,
) -> int:
    db_logger.debug(f"Delete McpMarketConfig record: mcp_market_config_id={mcp_market_config_id}")

    try:
        result = db.query(McpMarketConfig).filter(
            McpMarketConfig.id == mcp_market_config_id,
            McpMarketConfig.tenant_id == tenant_id,
        ).delete(synchronize_session=False)
        db.commit()

        if result > 0:
            db_logger.info(f"McpMarketConfig record deleted successfully: (ID: {mcp_market_config_id})")
        else:
            db_logger.warning(f"The mcp market config record does not exist, and cannot be deleted: id={mcp_market_config_id}")
        return result
    except Exception as e:
        db_logger.error(
            "Failed to delete mcp market config record: config_id=%s error_type=%s",
            mcp_market_config_id,
            type(e).__name__,
        )
        db.rollback()
        raise
