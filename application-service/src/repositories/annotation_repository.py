"""Annotation data access (frozen port of the host ``AnnotationRepository``).

Covers both the management face (CRUD, settings, export, hit-log reads) and
the runtime face (hit counting and hit-log writes used by similarity
matching in the chat path).
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from ..models.annotation_model import (
    AppAnnotation,
    AppAnnotationHitLog,
    AppAnnotationSetting,
)


class AnnotationRepository:
    """Annotation repository."""

    def __init__(self, db: Session):
        self.db = db

    # ==================== Annotation CRUD ====================

    def create(
        self,
        app_id: UUID,
        workspace_id: UUID,
        created_by: UUID,
        question: str,
        answer: str,
        embedding: list[float] | None = None,
    ) -> AppAnnotation:
        """Create an annotation."""

        annotation = AppAnnotation(
            app_id=app_id,
            workspace_id=workspace_id,
            created_by=created_by,
            question=question,
            answer=answer,
            embedding=embedding,
            hit_count=0,
            is_active=1,
        )
        self.db.add(annotation)
        self.db.commit()
        self.db.refresh(annotation)
        return annotation

    def get_by_id(self, app_id: UUID, annotation_id: UUID) -> AppAnnotation | None:
        """Fetch an active annotation by id."""

        return self.db.query(AppAnnotation).filter(
            AppAnnotation.app_id == app_id,
            AppAnnotation.id == annotation_id,
            AppAnnotation.is_active == 1,
        ).first()

    def list_by_app(
        self,
        app_id: UUID,
        search: str | None = None,
        page: int = 1,
        pagesize: int = 20,
    ) -> tuple[list[AppAnnotation], int]:
        """Paginated active annotations of one app."""

        query = self.db.query(AppAnnotation).filter(
            AppAnnotation.app_id == app_id,
            AppAnnotation.is_active == 1,
        )

        if search:
            query = query.filter(
                or_(
                    AppAnnotation.question.ilike(f"%{search}%"),
                    AppAnnotation.answer.ilike(f"%{search}%"),
                )
            )

        total = query.count()
        items = query.order_by(AppAnnotation.created_at.desc()).offset(
            (page - 1) * pagesize
        ).limit(pagesize).all()
        return items, total

    @staticmethod
    def _active_update(app_id: UUID, annotation_id: UUID):
        return update(AppAnnotation).where(
            AppAnnotation.app_id == app_id,
            AppAnnotation.id == annotation_id,
            AppAnnotation.is_active == 1,
        )

    def update(
        self,
        app_id: UUID,
        annotation_id: UUID,
        question: str | None = None,
        answer: str | None = None,
        embedding: list[float] | None = None,
    ) -> AppAnnotation | None:
        """Update an annotation; None when missing."""

        changes = {"question": question, "answer": answer, "embedding": embedding}
        changes = {key: value for key, value in changes.items() if value is not None}
        if not changes:
            return self.get_by_id(app_id, annotation_id)

        annotation = self.db.scalar(
            self._active_update(app_id, annotation_id)
            .values(**changes)
            .returning(AppAnnotation)
            .execution_options(populate_existing=True)
        )
        if annotation is not None:
            self.db.commit()
        return annotation

    def delete(self, app_id: UUID, annotation_id: UUID) -> bool:
        """Soft-delete an annotation."""

        deleted = self.db.scalar(
            self._active_update(app_id, annotation_id)
            .values(is_active=0)
            .returning(AppAnnotation.id)
        )
        if deleted is None:
            return False
        self.db.commit()
        return True

    def get_all_active_by_app(self, app_id: UUID) -> list[AppAnnotation]:
        """All active annotations of one app (export)."""

        return self.db.query(AppAnnotation).filter(
            AppAnnotation.app_id == app_id,
            AppAnnotation.is_active == 1,
        ).all()

    def batch_create(
        self,
        app_id: UUID,
        workspace_id: UUID,
        created_by: UUID,
        items: list[dict],
    ) -> int:
        """Bulk-create annotations, one commit for the whole batch."""

        count = 0
        for item in items:
            annotation = AppAnnotation(
                app_id=app_id,
                workspace_id=workspace_id,
                created_by=created_by,
                question=item["question"],
                answer=item["answer"],
                embedding=item.get("embedding"),
                hit_count=0,
                is_active=1,
            )
            self.db.add(annotation)
            count += 1
        self.db.commit()
        return count

    def delete_all_by_app(self, app_id: UUID) -> int:
        """Soft-delete all active annotations of one app."""

        result = self.db.query(AppAnnotation).filter(
            AppAnnotation.app_id == app_id,
            AppAnnotation.is_active == 1,
        ).update({"is_active": 0}, synchronize_session=False)
        self.db.commit()
        return result

    # ==================== Annotation Setting ====================

    def get_setting_by_app(self, app_id: UUID) -> AppAnnotationSetting | None:
        """Fetch the annotation settings of one app."""

        return self.db.query(AppAnnotationSetting).filter(
            AppAnnotationSetting.app_id == app_id
        ).first()

    def create_or_update_setting(
        self,
        app_id: UUID,
        workspace_id: UUID,
        similarity_threshold: float | None = None,
        model_config_id: UUID | None = None,
        enabled: int | None = None,
    ) -> AppAnnotationSetting:
        """Create or update the annotation settings of one app."""

        setting = self.get_setting_by_app(app_id)
        if setting:
            if similarity_threshold is not None:
                setting.similarity_threshold = similarity_threshold
            if model_config_id is not None:
                setting.model_config_id = model_config_id
            if enabled is not None:
                setting.enabled = enabled
            self.db.commit()
            self.db.refresh(setting)
            return setting

        setting = AppAnnotationSetting(
            app_id=app_id,
            workspace_id=workspace_id,
            similarity_threshold=similarity_threshold or 0.85,
            model_config_id=model_config_id,
            enabled=enabled if enabled is not None else 0,
        )
        self.db.add(setting)
        self.db.commit()
        self.db.refresh(setting)
        return setting

    # ==================== Hit Log ====================

    def increment_hit_count(
        self, app_id: UUID, annotation_id: UUID
    ) -> tuple[str, str] | None:
        """Return the current match and commit the increment with its hit log."""
        row = self.db.execute(
            self._active_update(app_id, annotation_id)
            .values(hit_count=AppAnnotation.hit_count + 1)
            .returning(AppAnnotation.question, AppAnnotation.answer)
        ).one_or_none()
        return (row.question, row.answer) if row is not None else None

    def create_hit_log(
        self,
        annotation_id: UUID,
        query: str,
        matched_question: str,
        answer: str,
        similarity: float,
        app_id: UUID,
        source: str,
    ) -> AppAnnotationHitLog:
        """Record one annotation hit."""

        hit_log = AppAnnotationHitLog(
            annotation_id=annotation_id,
            app_id=app_id,
            source=source,
            query=query,
            matched_question=matched_question,
            answer=answer,
            similarity=similarity,
        )
        self.db.add(hit_log)
        self.db.commit()
        self.db.refresh(hit_log)
        return hit_log

    def list_hit_logs_by_annotation(
        self,
        app_id: UUID,
        annotation_id: UUID,
        page: int = 1,
        pagesize: int = 20,
    ) -> tuple[list[AppAnnotationHitLog], int]:
        """Paginated hit history of one annotation, newest first."""

        query = self.db.query(AppAnnotationHitLog).filter(
            AppAnnotationHitLog.app_id == app_id,
            AppAnnotationHitLog.annotation_id == annotation_id
        )
        total = query.count()
        items = query.order_by(AppAnnotationHitLog.hit_at.desc()).offset(
            (page - 1) * pagesize
        ).limit(pagesize).all()
        return items, total


__all__ = ["AnnotationRepository"]
