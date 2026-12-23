"""父级分块文档存储（用于 Auto-merging Retriever）"""

import asyncio

from sqlalchemy import delete, select

from backend.infra.cache import cache
from backend.infra.database import AsyncSessionLocal
from backend.rag.models import ParentChunk


class ParentChunkStore:
    """基于 MySQL + Redis 的父级分块存储。"""

    # 将父分块 ORM 记录转换为检索使用的字典。
    @staticmethod
    def _to_dict(item: ParentChunk) -> dict:
        return {
            "text": item.text,
            "filename": item.filename,
            "file_type": item.file_type,
            "file_path": item.file_path,
            "page_number": item.page_number,
            "chunk_id": item.chunk_id,
            "parent_chunk_id": item.parent_chunk_id,
            "root_chunk_id": item.root_chunk_id,
            "chunk_level": item.chunk_level,
            "chunk_idx": item.chunk_idx,
        }

    # 根据父块编号生成独立缓存键。
    @staticmethod
    def _cache_key(chunk_id: str) -> str:
        # 设置redis的键，避免键冲突
        return f"parent_chunk:{chunk_id}"

    async def aupsert_documents(self, docs: list[dict]) -> int:
        """写入/更新父级分块，返回写入条数。"""
        if not docs:
            return 0

        upserted = 0
        cache_payloads = []
        async with AsyncSessionLocal() as db:
            for doc in docs:
                chunk_id = (doc.get("chunk_id") or "").strip()
                if not chunk_id:
                    continue

                stmt = select(ParentChunk).where(ParentChunk.chunk_id == chunk_id)
                record = (await db.execute(stmt)).scalar_one_or_none()
                payload = {
                    "text": doc.get("text", ""),
                    "filename": doc.get("filename", ""),
                    "file_type": doc.get("file_type", ""),
                    "file_path": doc.get("file_path", ""),
                    "page_number": int(doc.get("page_number", 0) or 0),
                    "parent_chunk_id": doc.get("parent_chunk_id", ""),
                    "root_chunk_id": doc.get("root_chunk_id", ""),
                    "chunk_level": int(doc.get("chunk_level", 0) or 0),
                    "chunk_idx": int(doc.get("chunk_idx", 0) or 0),
                }
                cache_payload = {"chunk_id": chunk_id, **payload}
                if record:
                    for key, value in payload.items():
                        setattr(record, key, value)
                else:
                    db.add(ParentChunk(chunk_id=chunk_id, **payload))
                cache_payloads.append((chunk_id, cache_payload))
                upserted += 1

            await db.commit()

        for chunk_id, payload in cache_payloads:
            await cache.aset_json(self._cache_key(chunk_id), payload)
        return upserted

    def upsert_documents(self, docs: list[dict]) -> int:
        """仅供同步调用者使用；异步请求路径必须 await aupsert_documents。"""
        return asyncio.run(self.aupsert_documents(docs))

    # 先查询父块缓存，再从数据库补齐缺失项。
    async def aget_documents_by_ids(self, chunk_ids: list[str]) -> list[dict]:
        if not chunk_ids:
            return []

        ordered_results = {}
        missing_ids = []
        for chunk_id in chunk_ids:
            key = (chunk_id or "").strip()
            if not key:
                continue
            cached = await cache.aget_json(self._cache_key(key))
            if cached:
                ordered_results[key] = cached
            else:
                missing_ids.append(key)

        if missing_ids:
            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    select(ParentChunk).where(ParentChunk.chunk_id.in_(missing_ids))
                )
                rows = result.scalars().all()
                for row in rows:
                    payload = self._to_dict(row)
                    ordered_results[row.chunk_id] = payload
                    await cache.aset_json(self._cache_key(row.chunk_id), payload)

        return [ordered_results[item] for item in chunk_ids if item in ordered_results]

    def get_documents_by_ids(self, chunk_ids: list[str]) -> list[dict]:
        """仅供同步调用者使用；异步请求路径必须 await aget_documents_by_ids。"""
        return asyncio.run(self.aget_documents_by_ids(chunk_ids))

    async def adelete_by_filename(self, filename: str) -> int:
        """按文件名删除父级分块，返回删除条数。"""
        if not filename:
            return 0

        async with AsyncSessionLocal() as db:
            result = await db.execute(select(ParentChunk).where(ParentChunk.filename == filename))
            rows = result.scalars().all()
            chunk_ids = [row.chunk_id for row in rows]
            deleted = len(chunk_ids)
            if deleted > 0:
                await db.execute(delete(ParentChunk).where(ParentChunk.filename == filename))
                await db.commit()
                for chunk_id in chunk_ids:
                    await cache.adelete(self._cache_key(chunk_id))
            return deleted

    def delete_by_filename(self, filename: str) -> int:
        """仅供同步调用者使用；异步请求路径必须 await adelete_by_filename。"""
        return asyncio.run(self.adelete_by_filename(filename))
