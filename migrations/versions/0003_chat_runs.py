"""新增可恢复的聊天生成任务表，关联稳定的用户与助手消息编号。

迁移版本：0003_chat_runs"""

import sqlalchemy as sa
from alembic import op

revision = "0003_chat_runs"
down_revision = "0002_secure_catalog"
branch_labels = None
depends_on = None


# 按本修订定义创建持久聊天生成任务表。
def upgrade():
    op.create_table(
        "chat_runs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "session_ref_id",
            sa.Integer(),
            sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("request_id", sa.String(64), nullable=False),
        sa.Column(
            "human_message_id",
            sa.Integer(),
            sa.ForeignKey("chat_messages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "assistant_message_id",
            sa.Integer(),
            sa.ForeignKey("chat_messages.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("owner", sa.String(64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("rag_steps", sa.JSON(), nullable=False),
        sa.Column("options", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("user_id", "request_id", name="uq_chat_run_request"),
    )
    for name in ["user_id", "session_ref_id", "status"]:
        op.create_index("ix_chat_runs_" + name, "chat_runs", [name])


# 按依赖逆序撤销本修订新增的持久聊天生成任务表。
def downgrade():
    op.drop_table("chat_runs")
