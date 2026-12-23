"""定义聊天会话与回答生成的数据库模型、关联和约束。"""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, backref, mapped_column, relationship

from backend.common.models import Base, CreatedAtMixin, UpdatedAtMixin


class ChatSession(Base, CreatedAtMixin, UpdatedAtMixin):
    __tablename__ = "chat_sessions"
    __table_args__ = (UniqueConstraint("user_id", "session_id", name="uq_user_session"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_id: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    user = relationship("User", backref=backref("sessions", cascade="all, delete-orphan"))
    messages = relationship("ChatMessage", back_populates="session", cascade="all, delete-orphan")


class ChatMessage(Base):
    """聊天消息表（ChatMessage）ORM 模型。"""

    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    session_ref_id: Mapped[int] = mapped_column(
        ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    message_type: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    rag_trace: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    session = relationship("ChatSession", back_populates="messages")


class ChatRun(Base, CreatedAtMixin, UpdatedAtMixin):
    """独立于浏览器连接的生成任务，关联一条持续更新的助手消息。"""

    __tablename__ = "chat_runs"
    __table_args__ = (UniqueConstraint("user_id", "request_id", name="uq_chat_run_request"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    session_ref_id: Mapped[int] = mapped_column(
        ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True
    )
    # 客户端提交的幂等请求编号。
    request_id: Mapped[str] = mapped_column(String(64))
    # 本次生成对应的稳定用户消息编号。
    human_message_id: Mapped[int] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE")
    )
    # 始终更新同一条助手消息，续传不会重复插入。
    assistant_message_id: Mapped[int] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), unique=True
    )
    status: Mapped[str] = mapped_column(String(20), default="running", index=True)
    # 创建任务的进程实例，用于发现重启后的遗留运行任务。
    owner: Mapped[str] = mapped_column(String(64))
    # 每次快照保存递增，用于订阅端判断是否有新内容。
    revision: Mapped[int] = mapped_column(Integer, default=0)
    rag_steps: Mapped[list] = mapped_column(JSON, default=list)
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
