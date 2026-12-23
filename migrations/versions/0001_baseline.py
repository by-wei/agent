"""冻结原有业务表的迁移基线，包含用户、会话、消息、父分块和长期记忆。

迁移版本：0001_baseline"""

import sqlalchemy as sa
from alembic import op

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


# 按本修订定义创建用户、聊天、父块与长期记忆基线表。
def upgrade():
    # 以下为本修订固化的迁移操作。
    op.create_table(
        "parent_chunks",
        sa.Column("chunk_id", sa.String(length=512), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("file_type", sa.String(length=50), nullable=False),
        sa.Column("file_path", sa.String(length=1024), nullable=False),
        sa.Column("page_number", sa.Integer(), nullable=False),
        sa.Column("parent_chunk_id", sa.String(length=512), nullable=False),
        sa.Column("root_chunk_id", sa.String(length=512), nullable=False),
        sa.Column("chunk_level", sa.Integer(), nullable=False),
        sa.Column("chunk_idx", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("chunk_id"),
    )
    op.create_index(op.f("ix_parent_chunks_filename"), "parent_chunks", ["filename"], unique=False)
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), nullable=False, comment="编号"),
        sa.Column("username", sa.String(length=100), nullable=False, comment="用户名"),
        sa.Column("password_hash", sa.String(length=255), nullable=False, comment="用户加密密码"),
        sa.Column("role", sa.String(length=20), nullable=False, comment="用户身份"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_users_id"), "users", ["id"], unique=False)
    op.create_index(op.f("ix_users_username"), "users", ["username"], unique=True)
    op.create_table(
        "chat_sessions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.String(length=120), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "session_id", name="uq_user_session"),
    )
    op.create_index(op.f("ix_chat_sessions_id"), "chat_sessions", ["id"], unique=False)
    op.create_index(
        op.f("ix_chat_sessions_session_id"), "chat_sessions", ["session_id"], unique=False
    )
    op.create_index(op.f("ix_chat_sessions_user_id"), "chat_sessions", ["user_id"], unique=False)
    op.create_table(
        "chat_messages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("session_ref_id", sa.Integer(), nullable=False),
        sa.Column("message_type", sa.String(length=20), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("timestamp", sa.DateTime(), nullable=False),
        sa.Column("rag_trace", sa.JSON(), nullable=True),
        sa.ForeignKeyConstraint(["session_ref_id"], ["chat_sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_chat_messages_id"), "chat_messages", ["id"], unique=False)
    op.create_index(
        op.f("ix_chat_messages_session_ref_id"), "chat_messages", ["session_ref_id"], unique=False
    )
    op.create_table(
        "user_memories",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("memory_type", sa.String(length=20), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("scope_type", sa.String(length=20), nullable=False),
        sa.Column("scope_id", sa.String(length=128), nullable=False),
        sa.Column("importance", sa.Integer(), nullable=False),
        sa.Column("source_session_id", sa.String(length=120), nullable=True),
        sa.Column("source_message_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("last_accessed_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            "memory_type IN ('profile', 'fact', 'episodic')", name="ck_user_memories_type"
        ),
        sa.CheckConstraint(
            "scope_type IN ('user', 'project', 'task', 'document')", name="ck_user_memories_scope"
        ),
        sa.CheckConstraint(
            "status IN ('active', 'archived', 'deleted')", name="ck_user_memories_status"
        ),
        sa.CheckConstraint("importance BETWEEN 1 AND 5", name="ck_user_memories_importance"),
        sa.CheckConstraint("revision >= 1", name="ck_user_memories_revision"),
        sa.ForeignKeyConstraint(["source_message_id"], ["chat_messages.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_user_memories_lookup",
        "user_memories",
        ["user_id", "status", "scope_type", "scope_id", "memory_type"],
        unique=False,
    )
    op.create_index(
        op.f("ix_user_memories_source_message_id"),
        "user_memories",
        ["source_message_id"],
        unique=False,
    )
    # 本段迁移操作结束。


# 按依赖逆序撤销本修订新增的用户、聊天、父块与长期记忆基线表。
def downgrade():
    # 以下为本修订固化的迁移操作。
    op.drop_index(op.f("ix_user_memories_source_message_id"), table_name="user_memories")
    op.drop_index("ix_user_memories_lookup", table_name="user_memories")
    op.drop_table("user_memories")
    op.drop_index(op.f("ix_chat_messages_session_ref_id"), table_name="chat_messages")
    op.drop_index(op.f("ix_chat_messages_id"), table_name="chat_messages")
    op.drop_table("chat_messages")
    op.drop_index(op.f("ix_chat_sessions_user_id"), table_name="chat_sessions")
    op.drop_index(op.f("ix_chat_sessions_session_id"), table_name="chat_sessions")
    op.drop_index(op.f("ix_chat_sessions_id"), table_name="chat_sessions")
    op.drop_table("chat_sessions")
    op.drop_index(op.f("ix_users_username"), table_name="users")
    op.drop_index(op.f("ix_users_id"), table_name="users")
    op.drop_table("users")
    op.drop_index(op.f("ix_parent_chunks_filename"), table_name="parent_chunks")
    op.drop_table("parent_chunks")
    # 本段迁移操作结束。
