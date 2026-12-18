"""One optimistic revision for application metadata and all draft types."""
import logging
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.error_codes import BizCode
from app.core.exceptions import BusinessException
from app.models.app_model import App

logger = logging.getLogger(__name__)


def check_version(app_id: UUID, expected: int, actual: int | None) -> None:
    if actual != expected:
        logger.warning("app_config_version_conflict", extra={
            "app_id": str(app_id), "expected_version": expected, "actual_version": actual,
        })
        raise BusinessException(
            "当前应用配置已被其他页面或用户修改，请重新加载最新配置后再保存。",
            BizCode.APP_CONFIG_VERSION_CONFLICT,
        )


def advance_version(db: Session, app_id: UUID, expected: int, **metadata) -> int:
    """Claim the app row before reading or creating child records in this transaction."""
    stmt = (
        update(App)
        .where(App.id == app_id, App.is_active.is_(True), App.config_version == expected)
        .values(**metadata, config_version=App.config_version + 1)
        .returning(App.config_version)
        .execution_options(synchronize_session=False, autoflush=False)
    )
    version = db.execute(stmt).scalar_one_or_none()
    if version is None:
        db.rollback()
        check_version(app_id, expected, None)
    return version


def commit_snapshot(db: Session, obj, version: int):
    """Detach before commit so a later writer cannot change this response."""
    db.flush()
    db.refresh(obj)
    db.expunge(obj)
    obj.config_version = version
    db.commit()
    logger.info("app_config_updated", extra={
        "app_id": str(obj.id if isinstance(obj, App) else obj.app_id),
        "old_version": version - 1, "new_version": version,
    })
    return obj
