"""One optimistic concurrency token for metadata and every draft of an app."""
import logging
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.orm import Session

from ..errors import BizCode, BusinessException
from ..models.app_model import App
from ..utils.datetime_utils import utcnow_naive

logger = logging.getLogger(__name__)


def version_conflict(app_id: UUID, expected_version: int | None) -> BusinessException:
    logger.warning("app_config_version_conflict", extra={
        "app_id": str(app_id), "expected_version": expected_version,
    })
    return BusinessException(
        "当前应用配置已被其他页面或用户修改，请重新加载最新配置后再保存。",
        BizCode.APP_CONFIG_VERSION_CONFLICT,
    )


def advance_app_version(db: Session, app_id: UUID, expected_version: int | None) -> int:
    """Acquire the write right before reading or creating any child row.

    The UPDATE holds the app row until the caller commits the entire edit.
    None is reserved for legacy API-key clients and internal writers.
    """
    stmt = update(App).where(App.id == app_id, App.is_active.is_(True))
    if expected_version is not None:
        stmt = stmt.where(App.config_version == expected_version)
    stmt = stmt.values(
        config_version=App.config_version + 1, updated_at=utcnow_naive(),
    ).returning(App.config_version).execution_options(synchronize_session=False)
    with db.no_autoflush:
        version = db.execute(stmt).scalar_one_or_none()
    if version is None:
        db.rollback()
        raise version_conflict(app_id, expected_version)
    return version


def commit_app_edit(db: Session, row, app_id: UUID, version: int) -> None:
    """Freeze the exact response before releasing the database write lock."""
    db.flush()
    db.refresh(row)
    db.expunge(row)
    row.config_version = version
    db.commit()
    logger.info("app_config_updated", extra={
        "app_id": str(app_id), "old_version": version - 1, "new_version": version,
    })
