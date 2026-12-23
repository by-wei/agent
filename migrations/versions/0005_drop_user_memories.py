"""移除不再使用的用户长期记忆表 user_memories。

迁移版本：0005_drop_user_memories"""

import sqlalchemy as sa
from alembic import op

revision = "0005_drop_user_memories"
down_revision = "0004_memory_timestamps_default"
branch_labels = None
depends_on = None


# 直接删除长期记忆表（MySQL/SQLite 都会连同其索引和外键一起移除，避免 InnoDB 1553 报错）。
def upgrade():
    op.drop_table("user_memories")


# 回退时按 0004 迁移后的表结构重建 user_memories 表及索引。
def downgrade():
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
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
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
