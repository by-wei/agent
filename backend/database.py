import os

from dotenv import load_dotenv
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is required")

database_driver = make_url(DATABASE_URL).drivername
if database_driver != "mysql+asyncmy":
    raise RuntimeError(
        "DATABASE_URL must use the async MySQL driver, for example: "
        "mysql+asyncmy://root:password@127.0.0.1:3306/langchain_app?charset=utf8mb4"
    )

async_engine = create_async_engine(
    DATABASE_URL,
    echo=False,
    pool_pre_ping=True,
    pool_recycle=1800,
    pool_size=10,
    max_overflow=20,
)
AsyncSessionLocal = async_sessionmaker(
    bind=async_engine,
    class_=AsyncSession,
    autoflush=False,
    expire_on_commit=False,
)
SessionLocal = AsyncSessionLocal
engine = async_engine
Base = declarative_base()


async def init_db() -> None:
    # Delayed import to avoid circular dependency.
    import models  # noqa: F401

    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
