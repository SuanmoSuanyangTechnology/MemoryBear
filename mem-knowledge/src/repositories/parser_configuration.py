"""Configuration and rollback snapshots written inside the caller's transaction."""

from collections.abc import Callable
from typing import Any, cast
from uuid import UUID

from sqlalchemy import and_, inspect, or_, select, update
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from ..errors import KnowledgeError
from ..models.owned import (
    Document,
    DocumentParserConfig,
    DocumentProcessingRun,
    Knowledge,
    KnowledgeParserConfig,
    KnowledgeShare,
)
from ..parser_configuration import DocumentConfiguration, KnowledgeConfiguration, Scope, to_legacy
from ..parser_configuration.conversion import validate_values
from ..parser_configuration.entities import Configuration, ConfigurationError
from ..parser_configuration.fields import fields_for
from ..parser_configuration.legacy import document_configuration_from_legacy
from ..utils.datetime_utils import utcnow_naive

KnowledgeChange = Callable[[KnowledgeConfiguration | None], KnowledgeConfiguration]
DocumentChange = Callable[[DocumentConfiguration | None], DocumentConfiguration]


def _hide_configuration_values(error: Exception) -> None:
    """Keep SQL error classification, but never propagate credentials in loggable text."""
    if isinstance(error, StatementError):
        error.statement = None
        error.params = None
        error.args = ("Parser configuration persistence failed",)
        error.detail.clear()
        # Keep orig for SQLSTATE/retry classification, not as a rendered exception chain.
        error.__cause__ = None
        error.__context__ = None
        error.__suppress_context__ = True


def knowledge_configuration(owner: Knowledge) -> KnowledgeConfiguration:
    return cast(KnowledgeConfiguration, _loaded_configuration(owner, Scope.KNOWLEDGE))


def document_configuration(owner: Document) -> DocumentConfiguration:
    return cast(DocumentConfiguration, _loaded_configuration(owner, Scope.DOCUMENT))


def _loaded_configuration(owner: Any, scope: Scope) -> Configuration:
    row = owner.configuration
    if row is None:
        raise ConfigurationError("configuration_not_migrated")
    values = {
        spec.column: getattr(owner if spec.owner else row, spec.column)
        for spec in fields_for(scope)
    }
    values["extras"] = row.extras
    if scope == Scope.KNOWLEDGE:
        values.update(knowledge_type=owner.type, source=owner.source,
                      index_strategy=owner.index_strategy)
    return validate_values(values, scope)


class ParserConfigurationRepository:
    def __init__(self, session: Session):
        self.session = session

    def _knowledge(self, owner_id: UUID, lock: bool = False) -> Knowledge:
        statement = select(Knowledge).where(Knowledge.id == owner_id)
        if lock:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        owner = self.session.execute(statement).scalar_one_or_none()
        if owner is None:
            raise ConfigurationError("knowledge_not_found")
        return owner

    def _read(self, owner_id: UUID, scope: Scope, owner: Knowledge | None = None) -> Any:
        table = (
            KnowledgeParserConfig if scope == Scope.KNOWLEDGE else DocumentParserConfig
        ).__table__
        key = "knowledge_id" if scope == Scope.KNOWLEDGE else "document_id"
        row = (
            self.session.execute(select(table).where(table.c[key] == owner_id))
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        values = {spec.column: row[spec.column] for spec in fields_for(scope) if not spec.owner}
        values["extras"] = row["extras"]
        if scope == Scope.KNOWLEDGE:
            assert owner is not None
            values.update(
                knowledge_type=owner.type, source=owner.source, index_strategy=owner.index_strategy
            )
            values.update(
                {
                    spec.column: getattr(owner, spec.column)
                    for spec in fields_for(scope)
                    if spec.owner
                }
            )
        return validate_values(values, scope)

    def get_knowledge(self, owner_id: UUID) -> KnowledgeConfiguration | None:
        return self._read(owner_id, Scope.KNOWLEDGE, self._knowledge(owner_id))

    def effective_owner(self, owner_id: UUID) -> Knowledge:
        owner = self._knowledge(owner_id)
        if owner.permission_id == "Share":
            source_id = self.session.execute(
                select(KnowledgeShare.source_kb_id).where(KnowledgeShare.target_kb_id == owner_id)
            ).scalar_one_or_none()
            if source_id is None:
                raise ConfigurationError("shared_source_not_found")
            return self._knowledge(source_id)
        return owner

    def get_effective_knowledge(self, owner_id: UUID) -> KnowledgeConfiguration | None:
        owner = self.effective_owner(owner_id)
        return self._read(owner.id, Scope.KNOWLEDGE, owner)

    def get_document(self, owner_id: UUID) -> DocumentConfiguration | None:
        return self._read(owner_id, Scope.DOCUMENT)

    @staticmethod
    def _set_knowledge_fields(owner: Knowledge, config: KnowledgeConfiguration) -> None:
        if owner.type is not None and owner.type != config.knowledge_type:
            raise ConfigurationError("source_type_mismatch", "type")
        for name, value in {
            "type": config.knowledge_type,
            "source": config.source,
            "index_strategy": config.index_strategy,
        }.items():
            setattr(owner, name, value)
        for spec in fields_for(Scope.KNOWLEDGE):
            if spec.owner:
                setattr(owner, spec.column, getattr(config, spec.column))

    def _write(self, owner: Knowledge | Document, config: Configuration, exists: bool) -> None:
        config = validate_values(config.model_dump(), config.scope)
        table = (
            KnowledgeParserConfig if config.scope == Scope.KNOWLEDGE else DocumentParserConfig
        ).__table__
        key = "knowledge_id" if config.scope == Scope.KNOWLEDGE else "document_id"
        values = {
            spec.column: getattr(config, spec.column)
            for spec in fields_for(config.scope)
            if not spec.owner
        }
        values["extras"] = config.extras
        # Compute the snapshot before writing either representation.
        snapshot = to_legacy(config, include_extras=True)
        if exists:
            self.session.execute(table.update().where(table.c[key] == owner.id).values(**values))
        else:
            self.session.execute(table.insert().values(**{key: owner.id}, **values))
        cast(Any, owner).legacy_parser_config_snapshot = snapshot
        self.session.flush()
        self.session.expire(owner, ["configuration"])
        self.session.refresh(owner, ["configuration"])

    def write_knowledge(
        self, owner: Knowledge | UUID, change: KnowledgeChange, *, lock: bool = True
    ) -> KnowledgeConfiguration:
        try:
            with self.session.no_autoflush:
                new = isinstance(owner, Knowledge) and (
                    inspect(owner).transient or inspect(owner).pending
                )
                if new:
                    assert isinstance(owner, Knowledge)
                    config = change(None)
                    config = KnowledgeConfiguration.model_validate(config.model_dump())
                    self._set_knowledge_fields(owner, config)
                    self.session.add(owner)
                    self.session.flush([owner])
                owner_id = cast(UUID, owner.id) if isinstance(owner, Knowledge) else owner
                locked = self._knowledge(owner_id, lock=lock)
                current = self._read(owner_id, Scope.KNOWLEDGE, locked)
                source_before = {
                    spec.column: getattr(current, spec.column)
                    for spec in fields_for(Scope.KNOWLEDGE)
                    if current is not None and spec.api_path.startswith("sources.")
                }
                immutable = (
                    {
                        name: getattr(current, name)
                        for name in (
                            "knowledge_type",
                            "source",
                            "index_strategy",
                            "third_party_platform",
                        )
                    }
                    if current is not None
                    else {}
                )
                if not new:
                    config = change(current)
                for name, original in immutable.items():
                    if getattr(config, name) != original:
                        if name == "third_party_platform" and original is None:
                            config.require_complete_source()
                            continue
                        raise ConfigurationError("immutable_field", name)
                if any(getattr(config, name) != value for name, value in source_before.items()):
                    config.require_complete_source()
                self._set_knowledge_fields(locked, config)
                self._write(locked, config, current is not None)
                return config
        except Exception as exc:
            _hide_configuration_values(exc)
            self.session.rollback()
            raise

    def update_document_configuration(
        self, document: Document, owner: Knowledge,
        current: DocumentConfiguration, knowledge: KnowledgeConfiguration,
        proposed: DocumentConfiguration, *, confirm_group: bool = True,
    ) -> bool:
        """来源已封口或本轮仅预留尚未发布时，允许修改重解析配置。"""
        try:
            # 旧版占位首次确认时先以库版本做条件更新，避免拿到文档锁后再回写库。
            if confirm_group and knowledge.chunk_method is None and (
                document.chunk_policy_pending or current.chunk_method != proposed.chunk_method
            ):
                updated = self.session.scalar(
                    update(Knowledge)
                    .where(
                        Knowledge.id == owner.id,
                        Knowledge.workspace_id == owner.workspace_id,
                        Knowledge.updated_at == owner.updated_at,
                        Knowledge.status != 2,
                    )
                    .values(updated_at=utcnow_naive())
                    .returning(Knowledge.id)
                )
                if updated is None:
                    return False
                self.session.refresh(owner)
                if knowledge_configuration(owner) != knowledge:
                    return False
                knowledge = self.confirm_chunk_method(owner, proposed)
            changed = self.session.scalar(
                update(Document)
                .where(
                    Document.id == document.id,
                    Document.kb_id == owner.id,
                    Document.updated_at == document.updated_at,
                    Document.chunks_delete_requested_at.is_(None),
                    or_(
                        and_(Document.run != 1,
                             or_(Document.active_batch_id.is_(None), Document.progress < 0)),
                        and_(Document.active_batch_id.is_(None),
                             Document.last_completed_batch_id.is_not(None)),
                        and_(Document.active_batch_mode == "replace",
                             Document.active_batch_sealed_at.is_not(None)),
                        and_(Document.run == 0, Document.progress == 0,
                             Document.active_batch_mode == "replace",
                             Document.active_batch_id == document.active_batch_id),
                    ),
                    select(Knowledge.id).where(
                        Knowledge.id == owner.id,
                        Knowledge.workspace_id == owner.workspace_id,
                        Knowledge.status != 2,
                    ).exists(),
                )
                .values(
                    updated_at=utcnow_naive(),
                    chunk_policy_pending=(
                        False if knowledge.chunk_method is not None
                        else document.chunk_policy_pending
                    ),
                )
                .returning(Document.id)
            )
            if changed is None:
                return False
            # 在原文档条件更新取得写权限后读取最新发布状态，避免与发布者交错。
            if document.active_batch_id and document.run == 0 and document.progress <= 0:
                task = self.session.scalar(
                    select(DocumentProcessingRun.task_status).where(
                        DocumentProcessingRun.document_id == changed,
                        DocumentProcessingRun.source_batch_id == document.active_batch_id,
                    )
                )
                if task == "dispatch_unknown" or (document.progress == 0 and task != "reserved"):
                    return False
            # 同步核对旧写入口更新的配置和库默认值，冲突时由调用方回滚。
            self.session.refresh(owner)
            if self.get_document(changed) != current or knowledge_configuration(owner) != knowledge:
                return False
            self._write(document, proposed, exists=True)
            return True
        except Exception as exc:
            _hide_configuration_values(exc)
            raise

    def finalize_qa_upload(self, kb_id: UUID, document_id: UUID) -> None:
        """投递成功后仅补齐仍为空的分组，保留提交期间的其它设置。"""
        active_qa = (
            select(Document.id)
            .join(DocumentParserConfig, DocumentParserConfig.document_id == Document.id)
            .where(
                Document.kb_id == kb_id, Document.id == document_id,
                Document.chunks_delete_requested_at.is_(None),
                DocumentParserConfig.doc_type == "qa",
            )
        )
        unconfigured = select(KnowledgeParserConfig.knowledge_id).where(
            KnowledgeParserConfig.knowledge_id == kb_id,
            KnowledgeParserConfig.chunk_method.is_(None),
        )
        changed = self.session.scalar(
            update(Knowledge).where(
                Knowledge.id == kb_id, Knowledge.status != 2,
                unconfigured.exists(), active_qa.exists(),
            ).values(updated_at=utcnow_naive()).returning(Knowledge.id)
        )
        if changed is None:
            return
        owner = self._knowledge(kb_id)
        current = knowledge_configuration(owner)
        if current.chunk_method is None and self.session.scalar(select(active_qa.exists())):
            confirmed = current.model_copy(update={
                "chunk_method": "custom", "auto_questions": current.auto_questions or 0,
            })
            self._write(owner, confirmed, exists=True)

    def check_initial_group(self, kb_id: UUID, *, parent: bool) -> None:
        """在已有写入事务内检查有无异组文档。文档类型可变，不能只看 QA 标记。"""
        config = DocumentParserConfig
        conflict = (
            or_(config.chunk_method.is_distinct_from("parent_child"), config.doc_type == "qa")
            if parent else
            or_(config.chunk_method.is_(None), config.chunk_method == "parent_child")
        )
        incompatible = (
            select(Document.id)
            .outerjoin(config, config.document_id == Document.id)
            .where(Document.kb_id == kb_id, Document.chunk_policy_pending.is_not(True), conflict)
        )
        if self.session.scalar(select(incompatible.exists())):
            raise KnowledgeError.from_code("KB_DOCUMENT_CHUNK_MODE_CHANGE_FORBIDDEN")

    def confirm_chunk_method(
        self, owner: Knowledge, document: DocumentConfiguration, *, defer_qa: bool = False,
    ) -> KnowledgeConfiguration:
        """在已有的库写事务中复核组别，只用最新配置补齐尚未确定的分块参数。"""
        current = knowledge_configuration(owner)
        parent = document.chunk_method == "parent_child"
        if owner.status == 2:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
        if (parent and document.doc_type == "qa") or (
            current.chunk_method is not None and parent != (current.chunk_method == "parent_child")
        ):
            raise KnowledgeError.from_code("KB_DOCUMENT_CHUNK_MODE_CHANGE_FORBIDDEN")
        if current.chunk_method is not None:
            return current
        # 待投递 QA 的文档本身就是普通组证据；投递失败只需撤销该文档。
        if defer_qa and document.doc_type == "qa":
            return current
        self.check_initial_group(owner.id, parent=parent)
        updates: dict[str, Any] = {
            "chunk_method": document.chunk_method,
            "auto_questions": current.auto_questions or 0,
        }
        if document.doc_type != "qa":
            for spec in fields_for(Scope.DOCUMENT):
                if spec.api_path.startswith("chunking.") or spec.column == "auto_questions":
                    updates[spec.column] = getattr(document, spec.column)
        confirmed = current.model_copy(update=updates)
        self._write(owner, confirmed, exists=True)
        return confirmed

    def write_document(
        self, knowledge_id: UUID, owner: Document | UUID, change: DocumentChange,
        *, defer_qa: bool = False,
    ) -> DocumentConfiguration:
        try:
            with self.session.no_autoflush:
                knowledge = self._knowledge(knowledge_id, lock=True)
                initial = None
                if isinstance(owner, Document) and (
                    inspect(owner).transient or inspect(owner).pending
                ):
                    if owner.kb_id != knowledge_id:
                        raise ConfigurationError("document_knowledge_mismatch")
                    initial = change(None)
                    # 沿用写文档已有的锁，提交顺序始终是库、库配置、文档、文档配置。
                    if owner.chunk_policy_pending is False:
                        self.confirm_chunk_method(knowledge, initial, defer_qa=defer_qa)
                    self.session.add(owner)
                    self.session.flush([owner])
                owner_id = cast(UUID, owner.id) if isinstance(owner, Document) else owner
                locked = self.session.execute(
                    select(Document)
                    .where(Document.id == owner_id, Document.kb_id == knowledge_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                ).scalar_one_or_none()
                if locked is None:
                    raise ConfigurationError("document_not_found")
                current = self._read(owner_id, Scope.DOCUMENT)
                config = initial if initial is not None else change(current)
                self._write(locked, config, current is not None)
                return config
        except Exception as exc:
            _hide_configuration_values(exc)
            self.session.rollback()
            raise

    def write_legacy_document(
        self, knowledge_id: UUID, owner: Document | UUID, data: dict[str, Any],
    ) -> DocumentConfiguration:
        def change(current: DocumentConfiguration | None) -> DocumentConfiguration:
            knowledge = self.get_knowledge(knowledge_id)
            if knowledge is None:
                raise ConfigurationError("configuration_not_migrated")
            return document_configuration_from_legacy(data, knowledge, current=current)

        return self.write_document(knowledge_id, owner, change)


class AsyncParserConfigurationRepository:
    """SQLAlchemy's async bridge keeps exactly the same transaction and lock ordering."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_knowledge(self, owner_id: UUID) -> KnowledgeConfiguration | None:
        return await self.session.run_sync(
            lambda session: ParserConfigurationRepository(session).get_knowledge(owner_id)
        )

    async def get_effective_knowledge(self, owner_id: UUID) -> KnowledgeConfiguration | None:
        return await self.session.run_sync(
            lambda session: ParserConfigurationRepository(session).get_effective_knowledge(owner_id)
        )

    async def get_document(self, owner_id: UUID) -> DocumentConfiguration | None:
        return await self.session.run_sync(
            lambda session: ParserConfigurationRepository(session).get_document(owner_id)
        )

    async def write_knowledge(
        self, owner: Knowledge | UUID, change: KnowledgeChange, *, lock: bool = True
    ) -> KnowledgeConfiguration:
        return await self.session.run_sync(
            lambda session: ParserConfigurationRepository(session).write_knowledge(
                owner, change, lock=lock
            )
        )

    async def write_document(
        self, knowledge_id: UUID, owner: Document | UUID, change: DocumentChange,
        *, defer_qa: bool = False,
    ) -> DocumentConfiguration:
        return await self.session.run_sync(
            lambda session: ParserConfigurationRepository(session).write_document(
                knowledge_id, owner, change, defer_qa=defer_qa,
            )
        )

    async def write_legacy_document(
        self, knowledge_id: UUID, owner: Document | UUID, data: dict[str, Any],
    ) -> DocumentConfiguration:
        return await self.session.run_sync(
            lambda session: ParserConfigurationRepository(session).write_legacy_document(
                knowledge_id, owner, data
            )
        )


async def document_chunk_groups(
    db: AsyncSession, kb_ids: set[UUID], *, for_placeholder: bool = False,
) -> dict[UUID, set[bool | None]]:
    return await db.run_sync(load_document_chunk_groups, kb_ids, for_placeholder=for_placeholder)


def load_document_chunk_groups(
    db: Session, kb_ids: set[UUID], *, for_placeholder: bool = False,
) -> dict[UUID, set[bool | None]]:
    """仅在库级策略未确定时批量读取历史证据，不把旧版上传占位当作确认。"""
    if not kb_ids:
        return {}
    config = DocumentParserConfig
    query = (
        select(Document.kb_id, config.chunk_method, config.doc_type)
        .select_from(Document)
        .outerjoin(config, config.document_id == Document.id)
        .where(Document.kb_id.in_(kb_ids), Document.chunk_policy_pending.is_not(True))
        .distinct()
    )
    if for_placeholder:
        # 新 QA 尚未完成投递时能阻止跨组写入，但不能代替旧上传用户确认分组。
        # 历史 QA 的标记为 NULL，仍按已有证据继承。
        query = query.where(or_(
            config.doc_type.is_distinct_from("qa"),
            Document.chunk_policy_pending.is_(None),
            Document.last_completed_batch_id.is_not(None),
        ))
    rows = db.execute(query)
    result: dict[UUID, set[bool | None]] = {}
    for kb_id, method, doc_type in rows:
        groups = result.setdefault(kb_id, set())
        if method in {"default", "custom"}:
            groups.add(False)
        elif method == "parent_child" and doc_type != "qa":
            groups.add(True)
        else:
            groups.add(None)
    return result
