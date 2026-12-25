import asyncio
import uuid
from datetime import datetime
from typing import Optional

from redbear_model.bindings import client as references
from sqlalchemy import any_, bindparam, case, desc, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.core.exceptions import ResourceNotFoundException
from app.core.logging_config import get_db_logger
from app.models import Conversation, Message
from app.models.conversation_model import ConversationDetail

logger = get_db_logger()
_EXCLUDED_APP_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


def select_first_log_user_message(conversation_id):
    """Select the first visible user message with a non-blank body."""
    return (
        select(Message.content)
        .where(
            Message.conversation_id == conversation_id,
            Message.role == "user",
            Message.is_deleted.is_not(True),
            or_(
                Message.is_current.is_not(False),
                Message.meta_data["log_only"].as_string() == "true",
            ),
            Message.content.op("~")("[^[:space:]]"),
        )
        .order_by(Message.created_at.asc().nulls_last(), Message.id)
        .limit(1)
    )


class ConversationRepository:
    """Repository for Conversation entity, encapsulating CRUD operations."""

    def __init__(self, db: Session | AsyncSession):
        self.db = db

    def create_conversation(
            self,
            app_id: uuid.UUID,
            workspace_id: uuid.UUID,
            user_id: Optional[str] = None,
            title: Optional[str] = None,
            is_draft: bool = False,
            config_snapshot: Optional[dict] = None
    ) -> Conversation:
        """
        Create a new conversation record.

        Args:
            app_id: Application ID the conversation belongs to.
            workspace_id: Workspace ID where the conversation is created.
            user_id: Optional user ID associated with the conversation.
            title: Optional conversation title. Defaults to "New Conversation".
            is_draft: Whether the conversation is a draft.
            config_snapshot: Optional configuration snapshot.

        Returns:
            Conversation: Newly created Conversation instance.
        """
        conversation = Conversation(
            app_id=app_id,
            workspace_id=workspace_id,
            user_id=user_id,
            title=title or "New Conversation",
            is_draft=is_draft,
            config_snapshot=config_snapshot
        )
        self.db.add(conversation)
        return conversation

    def get_conversation_by_conversation_id(
            self,
            conversation_id: uuid.UUID,
            workspace_id: Optional[uuid.UUID] = None
    ) -> Conversation:
        """
        Retrieve a conversation by its ID, optionally filtered by workspace.

        Args:
            conversation_id: The UUID of the conversation.
            workspace_id: Optional workspace UUID to filter the conversation.

        Raises:
            ResourceNotFoundException: If conversation does not exist.

        Returns:
            Conversation: The matching Conversation instance.
        """
        logger.info(f"Fetching conversation: {conversation_id}")

        stmt = select(Conversation).where(Conversation.id == conversation_id)

        if workspace_id:
            stmt = stmt.where(Conversation.workspace_id == workspace_id)

        conversation = self.db.scalars(stmt).first()

        if not conversation:
            logger.warning(f"Conversation not found: {conversation_id}")
            raise ResourceNotFoundException("Conversation", str(conversation_id))

        logger.info(f"Conversation fetched successfully: {conversation_id}")
        return conversation

    async def get_summary_identity(
        self, conversation_id: uuid.UUID
    ) -> tuple[uuid.UUID, uuid.UUID] | None:
        """按会话实际所在空间核实归属，共享应用的配置所有者不能代替调用租户。"""
        stmt = select(Conversation.workspace_id).where(
            Conversation.id == conversation_id, Conversation.is_active.is_(True)
        )
        if isinstance(self.db, AsyncSession):
            workspace = await self.db.scalar(stmt)
        else:
            workspace = await asyncio.to_thread(self.db.scalar, stmt)
        if workspace is None:
            return None
        try:
            tenant = await asyncio.to_thread(references.active_tenant, workspace)
        except references.Unavailable:
            # 沿用无法核实身份时的纯文本摘要，不能借用模型所有者的渠道。
            return None
        return (tenant, workspace) if tenant is not None else None

    async def get_conversation_by_conversation_id_async(
            self,
            conversation_id: uuid.UUID,
            workspace_id: Optional[uuid.UUID] = None
    ) -> Conversation:
        logger.info(f"Fetching conversation: {conversation_id}")

        stmt = select(Conversation).where(Conversation.id == conversation_id)

        if workspace_id:
            stmt = stmt.where(Conversation.workspace_id == workspace_id)

        result = await self.db.execute(stmt)
        conversation = result.scalar_one_or_none()

        if not conversation:
            logger.warning(f"Conversation not found: {conversation_id}")
            raise ResourceNotFoundException("Conversation", str(conversation_id))

        logger.info(f"Conversation fetched successfully: {conversation_id}")
        return conversation

    async def get_conversation_by_user_id_async(
            self,
            user_id: uuid.UUID,
            workspace_id: uuid.UUID = None,
            is_activate: bool = True,
            page: int = 1,
            page_size: int = 20
    ) -> tuple[list[Conversation], int]:
        """Async version of get_conversation_by_user_id."""
        logger.info(f"Fetching conversation by user_id (async): {user_id}")

        stmt = select(Conversation).where(
            Conversation.user_id == str(user_id),
            Conversation.is_active.is_(is_activate),
            Conversation.app_id != _EXCLUDED_APP_ID
        )

        if workspace_id:
            stmt = stmt.where(Conversation.workspace_id == workspace_id)

        # Calculate total count
        count_result = await self.db.execute(
            select(func.count()).select_from(stmt.subquery())
        )
        total = int(count_result.scalar_one())

        # Apply ordering and pagination
        stmt = stmt.order_by(desc(Conversation.updated_at))
        stmt = stmt.offset((page - 1) * page_size).limit(page_size)

        result = await self.db.execute(stmt)
        conversations = list(result.scalars().all())
        logger.info(
            "Conversation fetched successfully (async)",
            extra={
                "user_id": str(user_id),
                "workspace_id": str(workspace_id),
                "total": total,
            }
        )
        return conversations, total

    async def get_active_conversation_count_async(self, user_id: uuid.UUID) -> int:
        """统计用户的活跃会话数（异步版本，用于 analytics）"""
        from sqlalchemy import func as sa_func
        stmt = select(sa_func.count()).select_from(Conversation).where(
            Conversation.user_id == str(user_id),
            Conversation.is_active.is_(True),
            Conversation.app_id != _EXCLUDED_APP_ID,
        )
        result = await self.db.execute(stmt)
        return int(result.scalar_one() or 0)

    async def get_active_conversation_count_by_user_ids_async(
        self,
        user_ids: list[uuid.UUID],
    ) -> int:
        """统计一批终端用户的活跃会话总数。"""
        if not user_ids:
            return 0
        result = await self.db.execute(
            self._build_get_active_conversation_count_by_user_ids_query(user_ids)
        )
        return int(result.scalar_one() or 0)

    def get_active_conversation_count_by_user_ids(
        self,
        user_ids: list[uuid.UUID],
    ) -> int:
        """统计一批终端用户的活跃会话总数。"""
        if not user_ids:
            return 0
        result = self.db.execute(
            self._build_get_active_conversation_count_by_user_ids_query(user_ids)
        )
        return int(result.scalar_one() or 0)

    def _build_get_active_conversation_count_by_user_ids_query(
        self,
        user_ids: list[uuid.UUID],
    ):
        user_ids_param = bindparam(
            "workspace_statistics_user_ids",
            value=[str(user_id) for user_id in user_ids],
            type_=ARRAY(Conversation.user_id.type),
        )
        stmt = select(func.count()).select_from(Conversation).where(
            Conversation.user_id == any_(user_ids_param),
            Conversation.is_active.is_(True),
            Conversation.app_id != _EXCLUDED_APP_ID,
        )
        return stmt

    async def get_pending_write_conversation_count_async(self, user_id: str) -> int:
        """统计有待写入长期记忆的会话数（message_seq > write_cursor）"""
        from sqlalchemy import func as sa_func
        from app.models.memory_message_model import MemoryMessage
        stmt = (
            select(sa_func.count(sa_func.distinct(Conversation.id)))
            .select_from(Conversation)
            .join(MemoryMessage, MemoryMessage.conversation_id == Conversation.id)
            .where(
                Conversation.user_id == user_id,
                MemoryMessage.message_seq > sa_func.coalesce(Conversation.write_cursor, 0),
            )
        )
        result = await self.db.execute(stmt)
        return int(result.scalar_one() or 0)

    async def get_pending_write_conversation_count_by_user_ids_async(
        self,
        user_ids: list[uuid.UUID],
    ) -> int:
        """统计一批终端用户中存在待写入消息的会话总数。"""
        if not user_ids:
            return 0
        result = await self.db.execute(
            self._build_get_pending_write_conversation_count_by_user_ids_query(user_ids)
        )
        return int(result.scalar_one() or 0)

    def get_pending_write_conversation_count_by_user_ids(
        self,
        user_ids: list[uuid.UUID],
    ) -> int:
        """统计一批终端用户中存在待写入消息的会话总数。"""
        if not user_ids:
            return 0
        result = self.db.execute(
            self._build_get_pending_write_conversation_count_by_user_ids_query(user_ids)
        )
        return int(result.scalar_one() or 0)

    def _build_get_pending_write_conversation_count_by_user_ids_query(
        self,
        user_ids: list[uuid.UUID],
    ):
        from app.models.memory_message_model import MemoryMessage

        user_ids_param = bindparam(
            "workspace_statistics_user_ids",
            value=[str(user_id) for user_id in user_ids],
            type_=ARRAY(Conversation.user_id.type),
        )
        stmt = (
            select(func.count(func.distinct(Conversation.id)))
            .select_from(Conversation)
            .join(MemoryMessage, MemoryMessage.conversation_id == Conversation.id)
            .where(
                Conversation.user_id == any_(user_ids_param),
                MemoryMessage.message_seq > func.coalesce(Conversation.write_cursor, 0),
            )
        )
        return stmt

    def list_conversations(
            self,
            app_id: uuid.UUID,
            workspace_id: uuid.UUID,
            user_id: Optional[str] = None,
            is_draft: Optional[bool] = None,
            page: int = 1,
            pagesize: int = 20
    ) -> tuple[list[Conversation], int]:
        """
        List conversations with optional filters and pagination.

        Args:
            app_id: Application ID filter.
            workspace_id: Workspace ID filter.
            user_id: Optional user ID filter.
            is_draft: Optional draft status filter.
            page: Page number (1-based).
            pagesize: Number of items per page.

        Returns:
            Tuple[List[Conversation], int]: List of Conversation instances and total count.
        """
        stmt = select(Conversation).where(
            Conversation.app_id == app_id,
            Conversation.workspace_id == workspace_id,
            Conversation.is_active.is_(True)
        )

        if user_id:
            stmt = stmt.where(Conversation.user_id == str(user_id))

        if is_draft is not None:
            stmt = stmt.where(Conversation.is_draft == is_draft)

        # Calculate total number of records
        total = int(self.db.execute(
            select(func.count()).select_from(stmt.subquery())
        ).scalar_one())

        # Apply pagination
        stmt = stmt.order_by(desc(Conversation.updated_at))
        stmt = stmt.offset((page - 1) * pagesize).limit(pagesize)

        conversations = list(self.db.scalars(stmt).all())

        logger.info(
            "Listed conversations successfully",
            extra={
                "app_id": str(app_id),
                "workspace_id": str(workspace_id),
                "returned": len(conversations),
                "total": total
            }
        )
        return conversations, total

    def list_app_conversations(
            self,
            app_id: uuid.UUID,
            workspace_id: uuid.UUID,
            is_draft: Optional[bool] = None,
            keyword: Optional[str] = None,
            start_date: Optional[datetime] = None,
            end_date: Optional[datetime] = None,
            page: int = 1,
            pagesize: int = 20,
    ) -> tuple[list[Conversation], int]:
        """
        查询应用日志会话列表（带分页和过滤）

        Args:
            app_id: 应用 ID
            workspace_id: 工作空间 ID
            is_draft: 是否草稿会话（None表示返回全部）
            keyword: 搜索关键词（匹配 messages 表的消息内容）
            start_date: 开始时间（筛选 created_at >= start_date，走索引）
            end_date: 结束时间（筛选 created_at <= end_date，走索引）
            page: 页码（从 1 开始）
            pagesize: 每页数量

        Returns:
            Tuple[List[Conversation], int]: (会话列表，总数)
        """
        base_conditions = [
            Conversation.app_id == app_id,
            Conversation.workspace_id == workspace_id,
            Conversation.is_active.is_(True),
        ]
        if is_draft is not None:
            base_conditions.append(Conversation.is_draft == is_draft)

        # 时间范围筛选（走 ix_app_call_logs_app_id_created_at 索引）
        if start_date:
            base_conditions.append(Conversation.created_at >= start_date)
        if end_date:
            base_conditions.append(Conversation.created_at <= end_date)

        base_stmt = select(Conversation).where(*base_conditions)

        if keyword:
            kw_pattern = f"%{keyword}%"
            # 用 EXISTS 替代 IN：找到第一条匹配就返回，避免全量子查询
            base_stmt = base_stmt.where(
                select(Message.conversation_id)
                .where(
                    Message.conversation_id == Conversation.id,
                    Message.content.ilike(kw_pattern),
                )
                .exists()
            )

        # Calculate total number of records
        total = int(self.db.execute(
            select(func.count()).select_from(base_stmt.subquery())
        ).scalar_one())

        # Apply pagination
        stmt = base_stmt.order_by(desc(Conversation.updated_at))
        stmt = stmt.offset((page - 1) * pagesize).limit(pagesize)

        conversations = list(self.db.scalars(stmt).all())

        logger.info(
            "Listed app conversations successfully",
            extra={
                "app_id": str(app_id),
                "workspace_id": str(workspace_id),
                "keyword": keyword,
                "returned": len(conversations),
                "total": total
            }
        )
        return conversations, total

    def list_v1_conversations(
            self,
            *,
            app_id: uuid.UUID,
            workspace_id: uuid.UUID,
            internal_user_id: str,
            page: int,
            page_size: int,
    ) -> tuple[list[Conversation], int]:
        """查询 v1 对外服务某个终端用户的发布态会话列表。"""
        stmt = select(Conversation).where(
            Conversation.app_id == app_id,
            Conversation.workspace_id == workspace_id,
            Conversation.user_id == internal_user_id,
            Conversation.is_active.is_(True),
            Conversation.is_draft.is_(False),
        )

        total = int(
            self.db.execute(
                select(func.count()).select_from(stmt.subquery())
            ).scalar_one()
        )

        stmt = stmt.order_by(desc(Conversation.updated_at))
        stmt = stmt.offset((page - 1) * page_size).limit(page_size)

        conversations = list(self.db.scalars(stmt).all())

        logger.info(
            "Listed v1 conversations successfully",
            extra={
                "app_id": str(app_id),
                "workspace_id": str(workspace_id),
                "internal_user_id": internal_user_id,
                "returned": len(conversations),
                "total": total,
            }
        )
        return conversations, total

    def get_conversation_for_app_log(
            self,
            conversation_id: uuid.UUID,
            app_id: uuid.UUID,
            workspace_id: uuid.UUID
    ) -> Conversation:
        """
        查询应用日志的会话详情

        Args:
            conversation_id: 会话 ID
            app_id: 应用 ID
            workspace_id: 工作空间 ID

        Returns:
            Conversation: 会话对象

        Raises:
            ResourceNotFoundException: 当会话不存在时
        """
        logger.info(f"Fetching conversation for app log: {conversation_id}")

        stmt = select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.app_id == app_id,
            Conversation.workspace_id == workspace_id,
            Conversation.is_active.is_(True)
        )

        conversation = self.db.scalars(stmt).first()

        if not conversation:
            logger.warning(f"Conversation not found: {conversation_id}")
            raise ResourceNotFoundException("会话", str(conversation_id))

        logger.info(f"Conversation fetched successfully: {conversation_id}")
        return conversation

    def soft_delete_conversation_by_conversation_id(
            self,
            conversation_id: uuid.UUID,
            workspace_id: uuid.UUID,
    ):
        """
        Soft delete a conversation by setting is_active to False.

        Args:
            conversation_id: The UUID of the conversation.
            workspace_id: Workspace ID for verification.
        """
        conversation = self.get_conversation_by_conversation_id(
            conversation_id,
            workspace_id
        )
        conversation.is_active = False

    def get_conversation_detail(
            self,
            conversation_id: uuid.UUID
    ) -> ConversationDetail | None:
        """
    Retrieve the detail of a conversation by its ID.

    Args:
        conversation_id (UUID): The unique identifier of the conversation.

    Returns:
        ConversationDetail or None: The conversation detail object if found,
        otherwise None.

    Notes:
        - This method queries the database but does not modify it.
        - The caller is responsible for handling the case where None is returned.
    """
        stmt = select(ConversationDetail).where(
            ConversationDetail.conversation_id == conversation_id
        )
        detail = self.db.scalars(stmt).first()
        return detail

    async def get_conversation_detail_async(
            self,
            conversation_id: uuid.UUID,
    ) -> ConversationDetail | None:
        """
    Retrieve the detail of a conversation by its ID (async).

    Args:
        conversation_id (UUID): The unique identifier of the conversation.

    Returns:
        ConversationDetail or None: The conversation detail object if found,
        otherwise None.

    Notes:
        - This method queries the database but does not modify it.
        - The caller is responsible for handling the case where None is returned.
        - Use this async variant when running under an AsyncSession.
    """
        stmt = select(ConversationDetail).where(
            ConversationDetail.conversation_id == conversation_id
        )
        result = await self.db.execute(stmt)
        return result.scalars().first()

    def add_conversation_detail(
            self,
            conversation_detail: ConversationDetail,
    ):
        """
        Add a new conversation detail record to the database session.

        Args:
            conversation_detail (ConversationDetail): The ORM object representing
                the conversation detail to add.

        Returns:
            ConversationDetail: The same object added to the session.

        Notes:
            - This method only adds the object to the current session.
            - It does not commit the transaction; commit/rollback is handled
              by the caller.
            - Useful for batch operations or transactional control.
        """
        self.db.add(conversation_detail)
        return conversation_detail


class MessageRepository:
    """Repository for Message entity, encapsulating CRUD operations."""

    def __init__(self, db: Session | AsyncSession):
        self.db = db

    def add_message(self, message: Message) -> Message:
        """
        Add a new message record to the conversation.

        Args:
            message (Message): The Message ORM object to be added.

        Returns:
            Message: The same message object added to the conversation.

        Notes:
            - This method only adds the object to the current conversation.
            - It does not commit the transaction; commit/rollback should be handled
              by the caller.
            - Useful for transactional control or batch operations.
        """
        self.db.add(message)
        return message

    def get_messages_by_conversation(
            self,
            conversation_id: uuid.UUID,
            current_only: bool = True
    ) -> list[Message]:
        """
        查询会话的所有消息（按时间正序）

        Args:
            conversation_id: 会话 ID
            current_only: If True, only return messages where is_current=True.
                         If False, return all messages (including all versions).

        Returns:
            List[Message]: 消息列表
        """
        stmt = select(Message).where(
            Message.conversation_id == conversation_id,
            Message.is_deleted.is_not(True),
        )

        if current_only:
            stmt = stmt.where(Message.is_current.is_not(False))

        assistant_rank = case((Message.role == "assistant", 1), else_=0)
        stmt = stmt.order_by(Message.created_at, assistant_rank, Message.id)

        messages = list(self.db.scalars(stmt).all())

        logger.info(
            "Fetched messages for conversation",
            extra={
                "conversation_id": str(conversation_id),
                "message_count": len(messages)
            }
        )
        return messages

    def get_message_by_conversation_id(
            self,
            conversation_id: uuid.UUID,
            limit: Optional[int] = None,
            current_only: bool = True
    ) -> list[Message]:
        """
        Retrieve messages by conversation ID.

        Args:
            conversation_id: The UUID of the conversation.
            limit: Optional limit on the number of messages returned.
            current_only: If True, only return messages where is_current=True.
                         If False, return all messages (including all versions).

        Returns:
            List[Message]: List of Message instances.
        """
        stmt = select(Message).where(
            Message.conversation_id == conversation_id,
            Message.is_deleted.is_not(True),
        )

        if current_only:
            stmt = stmt.where(Message.is_current.is_not(False))

        stmt = stmt.order_by(Message.created_at)

        if limit:
            stmt = stmt.limit(limit)

        messages = list(self.db.scalars(stmt).all())

        logger.info(
            "Fetched messages successfully",
            extra={
                "conversation_id": str(conversation_id),
                "returned": len(messages),
                "current_only": current_only
            }
        )
        return messages

    async def get_message_by_conversation_id_async(
            self,
            conversation_id: uuid.UUID,
            limit: Optional[int] = None,
            current_only: bool = True,
            offset: Optional[int] = None,
            keyword: str | None = None,
            start_at: datetime | None = None,
            end_at_exclusive: datetime | None = None,
    ) -> tuple[list[Message], int]:
        """Retrieve filtered messages for a conversation asynchronously.

        Args:
            conversation_id: Conversation UUID.
            limit: Optional maximum number of messages.
            current_only: Whether to return only current message versions.
            offset: Optional number of messages to skip.
            keyword: Optional keyword matched against message content.
            start_at: Optional inclusive creation-time lower bound.
            end_at_exclusive: Optional exclusive creation-time upper bound.

        Returns:
            Messages ordered by creation time and the filtered total count.
        """
        base_filter = [
            Message.conversation_id == conversation_id,
            Message.is_deleted.is_not(True),
        ]
        if current_only:
            base_filter.append(Message.is_current.is_not(False))
        if keyword is not None:
            base_filter.append(Message.content.icontains(keyword, autoescape=True))
        if start_at is not None:
            base_filter.append(Message.created_at >= start_at)
        if end_at_exclusive is not None:
            base_filter.append(Message.created_at < end_at_exclusive)

        stmt = (
            select(
                Message,
                func.count().over().label("total"),
            )
            .where(*base_filter)
            .order_by(Message.created_at.asc())
        )
        if offset is not None:
            stmt = stmt.offset(offset)
        if limit is not None:
            stmt = stmt.limit(limit)

        rows_result = await self.db.execute(stmt)
        rows_with_total = rows_result.all()
        if rows_with_total:
            total = int(rows_with_total[0].total)
            messages = [row[0] for row in rows_with_total]
        else:
            total_result = await self.db.execute(
                select(func.count(Message.id)).where(*base_filter)
            )
            total = int(total_result.scalar_one())
            messages = []

        logger.info(
            "Fetched messages successfully",
            extra={
                "conversation_id": str(conversation_id),
                "returned": len(messages),
                "current_only": current_only
            }
        )
        return messages, total

    def get_messages_since(
            self,
            conversation_id: uuid.UUID,
            since_at: Optional[datetime] = None,
            current_only: bool = True,
    ) -> list[Message]:
        """按时间边界读取会话消息，结果按时间正序返回。"""
        stmt = select(Message).where(
            Message.conversation_id == conversation_id,
            Message.is_deleted.is_not(True),
        )

        if current_only:
            stmt = stmt.where(Message.is_current.is_not(False))

        if since_at is not None:
            stmt = stmt.where(Message.created_at >= since_at)

        stmt = stmt.order_by(Message.created_at)
        messages = list(self.db.scalars(stmt).all())
        logger.debug(
            "Fetched messages since boundary",
            extra={
                "conversation_id": str(conversation_id),
                "since_at": since_at.isoformat() if since_at else None,
                "returned": len(messages),
                "current_only": current_only,
            }
        )
        return messages

    async def get_messages_since_async(
            self,
            conversation_id: uuid.UUID,
            since_at: Optional[datetime] = None,
            current_only: bool = True,
    ) -> list[Message]:
        """按时间边界异步读取会话消息，结果按时间正序返回。"""
        stmt = select(Message).where(
            Message.conversation_id == conversation_id,
            Message.is_deleted.is_not(True),
        )

        if current_only:
            stmt = stmt.where(Message.is_current.is_not(False))

        if since_at is not None:
            stmt = stmt.where(Message.created_at >= since_at)

        stmt = stmt.order_by(Message.created_at)
        result = await self.db.execute(stmt)
        messages = list(result.scalars().all())
        logger.debug(
            "Fetched messages since boundary",
            extra={
                "conversation_id": str(conversation_id),
                "since_at": since_at.isoformat() if since_at else None,
                "returned": len(messages),
                "current_only": current_only,
            }
        )
        return messages

    def get_recent_messages_from_other_conversations(
            self,
            *,
            app_id: uuid.UUID,
            user_id: str,
            exclude_conversation_id: uuid.UUID,
            limit: int,
            current_only: bool = True,
    ) -> list[Message]:
        """读取同应用同用户其他会话的最近消息，结果按时间正序返回。"""
        if not user_id or limit <= 0:
            return []

        stmt = (
            select(Message)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(
                Conversation.app_id == app_id,
                Conversation.user_id == user_id,
                Conversation.id != exclude_conversation_id,
                Message.is_deleted.is_not(True),
            )
            .order_by(Message.created_at.desc())
            .limit(limit)
        )

        if current_only:
            stmt = stmt.where(Message.is_current.is_not(False))

        messages = list(self.db.scalars(stmt).all())
        messages.reverse()
        logger.info(
            "Fetched recent messages from other conversations",
            extra={
                "app_id": str(app_id),
                "user_id": user_id,
                "exclude_conversation_id": str(exclude_conversation_id),
                "returned": len(messages),
                "current_only": current_only,
            }
        )
        return messages

    async def get_recent_messages_from_other_conversations_async(
            self,
            *,
            app_id: uuid.UUID,
            user_id: str,
            exclude_conversation_id: uuid.UUID,
            limit: int,
            current_only: bool = True,
    ) -> list[Message]:
        """异步读取同应用同用户其他会话的最近消息，结果按时间正序返回。"""
        if not user_id or limit <= 0:
            return []

        stmt = (
            select(Message)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(
                Conversation.app_id == app_id,
                Conversation.user_id == user_id,
                Conversation.id != exclude_conversation_id,
                Message.is_deleted.is_not(True),
            )
            .order_by(Message.created_at.desc())
            .limit(limit)
        )

        if current_only:
            stmt = stmt.where(Message.is_current.is_not(False))

        result = await self.db.execute(stmt)
        messages = list(result.scalars().all())
        messages.reverse()
        logger.info(
            "Fetched recent messages from other conversations",
            extra={
                "app_id": str(app_id),
                "user_id": user_id,
                "exclude_conversation_id": str(exclude_conversation_id),
                "returned": len(messages),
                "current_only": current_only,
            }
        )
        return messages
