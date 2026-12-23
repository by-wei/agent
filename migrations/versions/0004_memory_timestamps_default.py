"""为全仓业务表的创建与更新时间补充数据库服务端默认值。

迁移版本：0004_memory_timestamps_default"""

import sqlalchemy as sa
from alembic import op

revision = "0004_memory_timestamps_default"
down_revision = "0003_chat_runs"
branch_labels = None
depends_on = None

# 需统一由数据库服务端兜底时间默认值的表及列清单。
TIMESTAMP_COLUMNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("users", ("created_at",)),
    ("refresh_tokens", ("created_at",)),
    ("chat_sessions", ("created_at", "updated_at")),
    ("chat_messages", ("timestamp",)),
    ("chat_runs", ("created_at", "updated_at")),
    ("knowledge_bases", ("created_at",)),
    ("documents", ("created_at",)),
    ("document_versions", ("created_at",)),
    ("index_jobs", ("created_at", "updated_at")),
    ("user_memories", ("created_at", "updated_at")),
    ("parent_chunks", ("updated_at",)),
)


# 为全部自动时间戳列添加数据库默认 func.now()。
def upgrade():
    for table, columns in TIMESTAMP_COLUMNS:
        with op.batch_alter_table(table) as batch_op:
            for column in columns:
                batch_op.alter_column(
                    column,
                    existing_type=sa.DateTime(),
                    existing_nullable=False,
                    server_default=sa.func.now(),
                )


# 回退上述时间列的数据库服务端默认值。
def downgrade():
    for table, columns in reversed(TIMESTAMP_COLUMNS):
        with op.batch_alter_table(table) as batch_op:
            for column in reversed(columns):
                batch_op.alter_column(
                    column,
                    existing_type=sa.DateTime(),
                    existing_nullable=False,
                    server_default=None,
                )
