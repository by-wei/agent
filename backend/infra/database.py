"""按需创建异步数据库引擎和会话，统一检查、建表与资源关闭。"""

from functools import lru_cache

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.common.models import Base
from backend.core.config import get_settings


# 按需创建数据库引擎，避免在不同事件循环之间复用连接。
@lru_cache(maxsize=1)
def get_engine():
    # 同步检索工具会创建临时事件循环，因此避免跨循环复用数据库连接。
    return create_async_engine(
        get_settings().validate_database(),
        poolclass=NullPool,
        connect_args={"init_command": "SET time_zone = '+00:00'"},
    )


# 按需创建并缓存异步数据库会话工厂。
@lru_cache(maxsize=1)
def get_session_factory():
    return async_sessionmaker(
        bind=get_engine(), class_=AsyncSession, autoflush=False, expire_on_commit=False
    )


# 返回一个独立异步会话，供业务代码通过上下文管理器使用。
def AsyncSessionLocal() -> AsyncSession:
    return get_session_factory()()


# 执行轻量查询以检查数据库连接是否可用。
async def check_database() -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(text("SELECT 1"))


# 加载所有模型并补建缺失表，供显式开启的开发模式使用。
async def init_db() -> None:
    from backend.modules import load_all_models

    load_all_models()
    async with get_engine().begin() as connection:
        await connection.run_sync(Base.metadata.create_all)


# 释放数据库引擎并清空会话工厂缓存。
async def close_database() -> None:
    if get_engine.cache_info().currsize:
        await get_engine().dispose()
    get_session_factory.cache_clear()
    get_engine.cache_clear()


close_db = close_database


# 为请求提供会话，按执行结果提交或回滚并关闭会话。
async def get_session():
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


get_db = get_session
