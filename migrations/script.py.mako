# 文件用途：生成新的 Alembic 修订文件，保留版本关系和升级、回退操作入口。

"""${message}

迁移版本： ${up_revision}
前置版本： ${down_revision | comma,n}
"""
from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

# 本修订及其依赖关系由迁移生成器填写。
revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}
branch_labels = ${repr(branch_labels)}
depends_on = ${repr(depends_on)}

# 执行本修订定义的数据库结构升级。
def upgrade():
    ${upgrades if upgrades else "pass"}

# 按本修订定义撤销对应的数据库结构变化。
def downgrade():
    ${downgrades if downgrades else "pass"}
