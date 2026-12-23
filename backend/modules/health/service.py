"""实现服务健康检查的业务规则，协调仓储与下层能力。"""

import asyncio

from backend.core.config import get_settings
from backend.core.logging import get_logger
from backend.infra.cache import cache
from backend.infra.database import check_database

logger = get_logger(__name__)


# 检查缓存连接是否可用。
async def _redis_ready() -> None:
    await asyncio.to_thread(cache._get_client().ping)


# 检查向量数据库可访问性，不创建集合或写入数据。
async def _milvus_ready() -> None:
    from backend.infra.milvus import get_milvus_store

    await asyncio.to_thread(get_milvus_store()._get_client().list_collections, timeout=3)


# 按配置判断是否需要索引工作进程，并检查其心跳。
async def _worker_ready() -> None:
    from backend.modules.documents.repository import document_repository

    if not await document_repository.worker_ready():
        raise RuntimeError("INDEX_WORKER_NOT_READY")


# 并行检查数据库、缓存、向量库与工作进程，区分必要与可选依赖。
async def check_readiness() -> tuple[int, dict]:
    # 运行单项检查并记录可用状态，检查失败时保留稳定错误结果。
    async def probe(name: str, check):
        try:
            await asyncio.wait_for(check(), timeout=5)
            return name, "ok"
        except Exception:
            logger.warning("Readiness check failed: %s", name)
            return name, "unavailable"

    checks = dict(
        await asyncio.gather(
            probe("database", check_database),
            probe("redis", _redis_ready),
            probe("milvus", _milvus_ready),
        )
    )
    settings = get_settings()
    if settings.index_worker_required:
        checks["index_worker"] = (await probe("index_worker", _worker_ready))[1]
    ready = (
        checks["database"] == checks["milvus"] == "ok" and checks.get("index_worker", "ok") == "ok"
    )
    if settings.rate_limit_enabled and checks["redis"] != "ok":
        ready = False
    if ready and checks["redis"] == "ok":
        status = "ok"
    elif ready:
        status = "degraded"
    else:
        status = "unavailable"
    return (200 if ready else 503), {"status": status, "checks": checks}
