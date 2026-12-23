"""核对现有数据库与迁移基线，仅在结构匹配后接入 Alembic 管理。"""

import asyncio

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import MetaData, create_engine, inspect
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from backend.common.models import Base
from backend.core.config import PROJECT_ROOT, get_settings


# 比较现有表结构与冻结基线或当前模型，匹配后登记相应迁移版本。
def adopt_connection(connection) -> None:
    from backend.modules import load_all_models

    load_all_models()
    migration_context = MigrationContext.configure(connection, opts={"compare_type": True})
    if migration_context.get_current_heads():
        raise RuntimeError("This database is already managed by Alembic; use alembic upgrade head.")
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    if not compare_metadata(migration_context, Base.metadata):
        target = "head"
    else:
        engine = create_engine("sqlite://")
        try:
            with engine.begin() as baseline:
                cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
                cfg.attributes["connection"] = baseline
                command.upgrade(cfg, "0001_baseline")
                metadata = MetaData()
                metadata.reflect(
                    baseline,
                    only=[t for t in inspect(baseline).get_table_names() if t != "alembic_version"],
                )
                if compare_metadata(migration_context, metadata):
                    raise RuntimeError(
                        "Existing schema differs from the reviewed baseline. Refusing to adopt it."
                    )
            target = "0001_baseline"
        finally:
            engine.dispose()
    config.attributes["connection"] = connection
    command.stamp(config, target)


# 使用集中配置连接数据库并执行结构接入校验。
async def adopt_existing() -> None:
    engine = create_async_engine(get_settings().validate_database(), poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(adopt_connection)
    finally:
        await engine.dispose()


# 解析迁移辅助命令，执行已有数据库的基线接入。
def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["adopt"])
    parser.parse_args()
    asyncio.run(adopt_existing())


if __name__ == "__main__":
    main()
