"""配置异步数据库迁移环境，统一加载模型与集中配置中的连接信息。"""

import asyncio

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from backend.common.models import Base
from backend.core.config import get_settings
from backend.modules import load_all_models

load_all_models()


# 把连接和完整模型元数据交给 Alembic，在事务中执行迁移。
def migrate(connection):
    context.configure(connection=connection, target_metadata=Base.metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


# 按集中配置创建迁移专用异步引擎，执行后释放连接。
async def migrate_async():
    engine = create_async_engine(get_settings().validate_database(), poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    context.configure(
        url=get_settings().validate_database(),
        target_metadata=Base.metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()
elif context.config.attributes.get("connection") is not None:
    migrate(context.config.attributes["connection"])
else:
    asyncio.run(migrate_async())
