"""将旧语料登记到版本目录，保留已有分块、向量和 BM25 统计。"""

import asyncio
import hashlib
from collections import defaultdict
from pathlib import Path

from sqlalchemy import select

from backend.core.config import get_settings
from backend.infra.milvus import get_milvus_store
from backend.modules.documents.models import Document, DocumentVersion, SystemState
from backend.modules.documents.repository import db_now, document_repository, identity
from backend.modules.knowledge.models import DEFAULT_KB, KnowledgeBase
from backend.rag.models import ParentChunk


# 幂等登记旧默认语料及其分块映射，为授权版本检索建立目录。
async def import_legacy_corpus():
    async with document_repository.factory() as db:
        if await db.get(SystemState, "legacy_catalog_import_v1"):
            return
    store = get_milvus_store()
    present = await asyncio.to_thread(store.has_collection)
    rows = []
    if present:
        rows = await asyncio.to_thread(
            store.query_all, "", ["filename", "chunk_id", "parent_chunk_id", "root_chunk_id"]
        )
    groups = defaultdict(list)
    for row in rows:
        groups[row["filename"]].append(row)
    async with document_repository.factory() as db, db.begin():
        await db.execute(
            select(KnowledgeBase).where(KnowledgeBase.id == DEFAULT_KB).with_for_update()
        )
        if await db.get(SystemState, "legacy_catalog_import_v1"):
            return
        for filename, chunks in groups.items():
            doc_stmt = select(Document).where(
                Document.knowledge_base_id == DEFAULT_KB,
                Document.filename == filename,
            )
            doc = (await db.execute(doc_stmt)).scalar_one_or_none()
            if doc is not None:
                continue
            parents_stmt = select(ParentChunk).where(ParentChunk.filename == filename)
            parents = (await db.execute(parents_stmt)).scalars().all()
            parent_ids = {r.chunk_id for r in parents}
            doc = Document(
                id=identity("doc"),
                knowledge_base_id=DEFAULT_KB,
                filename=filename,
                publication_fence=1,
                retired=False,
            )
            db.add(doc)
            await db.flush()
            source = get_settings().upload_dir / filename
            if not source.exists() and parents:
                source = Path(parents[0].file_path)
            version = DocumentVersion(
                id=identity("ver"),
                document_id=doc.id,
                version_number=1,
                publication_fence=1,
                status="published",
                content_sha256=hashlib.sha256(
                    "\n".join(sorted(r["chunk_id"] for r in chunks)).encode()
                ).hexdigest(),
                build_fingerprint="legacy",
                source_path=str(source),
                collection_name=store.collection_name,
                legacy=True,
                manifest={
                    "leaf_ids": sorted({r["chunk_id"] for r in chunks}),
                    "parent_ids": sorted(parent_ids),
                },
                published_at=await db_now(db),
            )
            db.add(version)
            await db.flush()
            doc.current_version_id = version.id
        db.add(SystemState(key="legacy_catalog_import_v1", value="complete"))
