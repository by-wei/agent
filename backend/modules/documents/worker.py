"""执行可恢复的分阶段索引任务，校验候选完整性后发布并按版本清理资源。"""

import asyncio
import hashlib
import os
import signal
import socket
from pathlib import Path
from uuid import uuid4

from sqlalchemy import delete, select

from backend.core.config import get_settings
from backend.core.logging import configure_logging, get_logger
from backend.infra.embedding import embedding_service
from backend.infra.version_vectors import get_version_store
from backend.modules.documents.exceptions import OwnershipLost
from backend.modules.documents.models import Document, DocumentVersion, VersionParentChunk
from backend.modules.documents.repository import document_repository

logger = get_logger(__name__)


# 按需导入并创建文档加载器，避免启动时加载解析依赖。
def make_loader():
    from backend.modules.documents.loader import DocumentLoader

    return DocumentLoader()


# 计算磁盘文件的 SHA-256 摘要。
def _file_sha256(file_path: str) -> str:
    return hashlib.sha256(Path(file_path).read_bytes()).hexdigest()


class IndexingWorker:
    # 注入目录、向量、嵌入和解析依赖，并生成独立工作进程标识。
    def __init__(
        self,
        ledger=document_repository,
        store=None,
        embeddings=embedding_service,
        loader=None,
    ):
        self.catalog = ledger
        self.store = store
        self.embeddings = embeddings
        self.loader = loader
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:12]}"

    # 校验源文件、解析三级分块、写入父块与叶子向量，核对完整性后发布。
    async def index(self, claim):
        async with self.catalog.factory() as db:
            version = await db.get(DocumentVersion, claim["version_id"])
            doc = await db.get(Document, version.document_id)
            source, filename, kb, document_id = (
                version.source_path,
                doc.filename,
                doc.knowledge_base_id,
                doc.id,
            )
        await self.catalog.stage(claim, "parse")
        if self.loader is None:
            self.loader = await asyncio.to_thread(make_loader)
        # 1. 核对落盘源文件摘要，防止索引内容与提交版本不一致。
        digest = await asyncio.to_thread(_file_sha256, source)
        if digest != version.content_sha256:
            raise ValueError("SOURCE_HASH_MISMATCH")
        docs = await asyncio.to_thread(self.loader.load_document, source, filename)
        # 2. 将解析器分块编号映射为版本内稳定编号，同步改写父子引用。
        ids = {
            d["chunk_id"]: hashlib.sha256(
                (claim["version_id"] + ":" + d["chunk_id"]).encode()
            ).hexdigest()
            for d in docs
        }
        for row in docs:
            row.update(
                chunk_id=ids[row["chunk_id"]],
                parent_chunk_id=ids.get(row.get("parent_chunk_id"), ""),
                root_chunk_id=ids.get(row.get("root_chunk_id"), ""),
                document_version_id=claim["version_id"],
                knowledge_base_id=kb,
                document_id=document_id,
                file_path=source,
                content_sha256=hashlib.sha256(row["text"].encode()).hexdigest(),
            )
        # 章节和段落保存在父块库，仅叶子分块写入向量索引。
        parents = [d for d in docs if d["chunk_level"] in {1, 2}]
        # 第三级叶子分块，作为密集召回和服务端 BM25 的索引单元。
        leaves = [d for d in docs if d["chunk_level"] == 3]
        if not leaves:
            raise ValueError("NO_LEAF_CHUNKS")
        await self.catalog.stage(claim, "parent_store")
        async with self.catalog.factory() as db, db.begin():
            await self.catalog.owned(db, claim, lock=True)
            await db.execute(
                delete(VersionParentChunk).where(
                    VersionParentChunk.version_id == claim["version_id"]
                )
            )
            db.add_all(
                [
                    VersionParentChunk(
                        chunk_id=d["chunk_id"], version_id=claim["version_id"], payload=d
                    )
                    for d in parents
                ]
            )
        # 3. 分批向独立版本集合写入向量，重试时按稳定编号覆盖。
        self.store = self.store or get_version_store()
        await asyncio.to_thread(self.store.init_collection)
        await self.catalog.stage(
            claim, "vector_store", {"total_chunks": len(leaves), "processed_chunks": 0}
        )
        for offset in range(0, len(leaves), 32):
            batch = leaves[offset : offset + 32]
            dense = await asyncio.to_thread(
                self.embeddings.get_embeddings, [r["text"] for r in batch]
            )
            await self.catalog.stage(
                claim, "vector_store", {"total_chunks": len(leaves), "processed_chunks": offset}
            )
            await asyncio.to_thread(self.store.write, batch, dense)
        await self.catalog.stage(
            claim, "verify", {"total_chunks": len(leaves), "processed_chunks": len(leaves)}
        )
        # 4. 写入后重新读取实际向量清单，核对编号、数量和内容摘要。
        persisted = await asyncio.to_thread(
            self.store.query_all,
            self.store.version_filter(claim["version_id"]),
            ["chunk_id", "content_sha256"],
        )
        # 本次应发布的叶子清单，必须与向量库实际结果完全一致。
        expected = {row["chunk_id"]: row["content_sha256"] for row in leaves}
        actual = {row["chunk_id"]: row["content_sha256"] for row in persisted}
        if actual != expected or len(persisted) != len(leaves):
            raise RuntimeError("VECTOR_MANIFEST_MISMATCH")
        async with self.catalog.factory() as db:
            stmt = select(VersionParentChunk.chunk_id).where(
                VersionParentChunk.version_id == claim["version_id"]
            )
            parent_ids = set((await db.execute(stmt)).scalars().all())
        if parent_ids != {row["chunk_id"] for row in parents}:
            raise RuntimeError("PARENT_MANIFEST_MISMATCH")
        await self.catalog.publish(
            claim, {"leaf_ids": sorted(expected), "parent_ids": sorted(parent_ids)}
        )

    # 确认版本可清理后精确删除其父块、向量与源文件。
    async def cleanup(self, claim):
        await self.catalog.stage(claim, "cleanup")
        async with self.catalog.factory() as db:
            version = await db.get(DocumentVersion, claim["version_id"])
            doc = await db.get(Document, version.document_id)
            if version.id in {doc.current_version_id, doc.pending_version_id}:
                raise OwnershipLost("VERSION_STILL_ACTIVE")
            # 旧语料仅更新目录状态，避免清理历史评测集合与原始数据。
            legacy, source = version.legacy, version.source_path
        if not legacy:
            self.store = self.store or get_version_store()
            await asyncio.to_thread(self.store.remove_version, claim["version_id"])
            async with self.catalog.factory() as db, db.begin():
                await self.catalog.owned(db, claim, lock=True)
                await db.execute(
                    delete(VersionParentChunk).where(
                        VersionParentChunk.version_id == claim["version_id"]
                    )
                )
            # 解析源文件绝对路径，并确认其处于上传目录及指定版本目录内。
            path = Path(source).resolve()
            if (
                not path.is_relative_to(get_settings().upload_dir.resolve())
                or claim["version_id"] not in path.parts
            ):
                raise ValueError("SOURCE_PATH_INVALID")
            await asyncio.to_thread(path.unlink, missing_ok=True)
        async with self.catalog.factory() as db, db.begin():
            job = await self.catalog.owned(db, claim, lock=True)
            version = await db.get(DocumentVersion, claim["version_id"])
            version.status = "cleaned"
            job.status = "completed"
            job.error_code = None

    # 领取一个持久任务，维持租约心跳并执行索引或清理。
    async def run_once(self):
        await self.catalog.worker_heartbeat(self.worker_id)
        # 领取结果包含任务、版本、工作进程和代次，是后续写入的所有权凭据。
        claim = await self.catalog.claim(self.worker_id)
        if claim is None:
            return False
        stop = asyncio.Event()

        # 执行任务期间周期续租；租约失效后，后续目录写入会被所有权检查拒绝。
        async def heartbeat():
            while not stop.is_set():
                await self.catalog.heartbeat(claim)
                await self.catalog.worker_heartbeat(self.worker_id)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=5)
                except TimeoutError:
                    pass

        # 独立续租任务；主流程结束后通过停止事件收尾。
        ticker = asyncio.create_task(heartbeat())
        logger.info(
            "Index job started job=%s action=%s version=%s",
            claim["id"],
            claim["action"],
            claim["version_id"],
        )
        try:
            if claim["action"] == "index":
                await self.index(claim)
            else:
                await self.cleanup(claim)
            logger.info(
                "Index job completed job=%s action=%s version=%s",
                claim["id"],
                claim["action"],
                claim["version_id"],
            )
        except OwnershipLost:
            logger.info("Index execution lost ownership job=%s", claim["id"])
        except Exception as exc:
            logger.error("Index job failed job=%s kind=%s", claim["id"], type(exc).__name__)
            error_code = (
                "INDEX_INVALID_DOCUMENT"
                if isinstance(exc, ValueError)
                else "INDEX_PROVIDER_UNAVAILABLE"
            )
            retryable = not isinstance(exc, (ValueError, FileNotFoundError))
            try:
                await self.catalog.fail(claim, error_code, retryable=retryable)
            except OwnershipLost:
                pass
        finally:
            stop.set()
            try:
                await ticker
            except OwnershipLost:
                pass
        return True

    # 持续登记工作进程心跳与处理任务，直到收到停止信号。
    async def run(self, stop):
        while not stop.is_set():
            try:
                worked = await self.run_once()
            except Exception as exc:
                logger.error("Worker iteration failed kind=%s", type(exc).__name__)
                worked = False
            if not worked:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=2)
                except TimeoutError:
                    pass


# 配置日志与退出信号，启动独立索引工作进程。
async def serve():
    from backend.infra.database import close_database

    settings = get_settings()
    settings.validate_startup()
    configure_logging(settings.log_level)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: loop.call_soon_threadsafe(stop.set))
    worker = IndexingWorker()
    logger.info("Index worker started worker_id=%s (waiting for jobs)", worker.worker_id)
    try:
        await worker.run(stop)
    finally:
        logger.info("Index worker stopped worker_id=%s", worker.worker_id)
        if worker.store:
            worker.store.close()
        await close_database()


if __name__ == "__main__":
    configure_logging("INFO")
    asyncio.run(serve())
