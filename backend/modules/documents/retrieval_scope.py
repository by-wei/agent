"""根据当前权限和已发布版本建立检索范围，召回与父块扩展时重新校验授权。"""

import asyncio
import json
from dataclasses import dataclass, field

from sqlalchemy import select

from backend.infra.embedding import embedding_service
from backend.infra.milvus import get_milvus_store
from backend.infra.parent_chunks import ParentChunkStore
from backend.infra.version_vectors import get_version_store
from backend.modules.auth.models import User
from backend.modules.documents.models import VersionParentChunk
from backend.modules.documents.repository import DocumentRepository, document_repository
from backend.rag.models import ParentChunk

# 每批过滤目标的上限，避免生成过大的标量过滤表达式。
FILTER_BATCH_SIZE = 1024


@dataclass
class RetrievalScope:
    user_id: int
    # 建立范围时的认证版本，用于发现退出全部会话等身份失效操作。
    auth_version: int
    knowledge_base_ids: list[str] | None
    # 本次已确认可访问的发布版本及旧分块白名单。
    targets: tuple = field(default_factory=tuple)
    # 权限和发布目录的权威查询入口。
    ledger: DocumentRepository = field(default_factory=lambda: document_repository)

    # 重新查询当前用户的有效权限和已发布版本，更新本轮检索目标。
    async def refresh(self):
        self.targets = await self.ledger.targets(
            self.user_id, self.knowledge_base_ids, self.auth_version
        )
        return self.targets

    def retrieve(self, query: str, candidate_k: int):
        """保留每个集合与过滤批次的候选，交给调用方统一重排后再截取。"""
        # 1. 每次召回前重新核对用户认证状态、成员授权与当前发布版本。
        targets = asyncio.run(self.refresh())
        if not targets:
            return []
        dense = embedding_service.get_embeddings([query])[0]
        # 按物理集合聚合新版本，使同集合授权版本在一次检索中统一排名。
        versions_by_collection = {}
        # 旧叶子编号到授权版本的映射，兼做结果白名单。
        legacy_owners = {}
        for target in targets:
            if target.legacy:
                for chunk_id in target.leaf_ids:
                    legacy_owners[chunk_id] = target
            else:
                versions_by_collection.setdefault(target.collection, {})[
                    (target.version_id, target.knowledge_base_id)
                ] = target

        # 2. 每个集合或过滤批次保留独立候选列表，等待上层统一重排。
        groups = []
        for versions in versions_by_collection.values():
            versions = list(versions.values())
            for offset in range(0, len(versions), FILTER_BATCH_SIZE):
                groups.append(
                    get_version_store().search_versions(
                        versions[offset : offset + FILTER_BATCH_SIZE], query, dense, candidate_k
                    )
                )

        if legacy_owners:
            sparse = embedding_service.get_sparse_embedding(query)
            ids = list(legacy_owners)
            for offset in range(0, len(ids), FILTER_BATCH_SIZE):
                batch_ids = ids[offset : offset + FILTER_BATCH_SIZE]
                clause = "chunk_level == 3 and chunk_id in " + json.dumps(
                    batch_ids, ensure_ascii=False
                )
                found = get_milvus_store().hybrid_retrieve(
                    dense, sparse, top_k=candidate_k, filter_expr=clause
                )
                allowed = set(batch_ids)
                groups.append(
                    [
                        {
                            **item,
                            "document_version_id": legacy_owners[item["chunk_id"]].version_id,
                            "knowledge_base_id": legacy_owners[item["chunk_id"]].knowledge_base_id,
                        }
                        for item in found
                        if item.get("chunk_id") in allowed
                    ]
                )

        # 不同集合和过滤批次的融合分数不可直接比较。
        # 各组按原排名交替输出，为重排关闭或失败的情况保留均衡候选。
        # 3. 交替取出各组候选并去重，重排不可用时仍保留各组原始顺序。
        rows = []
        seen = set()
        max_len = max((len(group) for group in groups), default=0)
        for index in range(max_len):
            for group in groups:
                if index >= len(group):
                    continue
                item = group[index]
                key = (
                    item.get("knowledge_base_id"),
                    item.get("document_version_id"),
                    item.get("chunk_id"),
                )
                if key not in seen:
                    seen.add(key)
                    rows.append(item)
        return rows

    # 扩展父块前重新检查授权，仅返回仍在当前发布范围内的父块。
    async def parents(self, chunk_ids):
        # 向上扩展已召回证据前，再次确认当前成员授权仍然有效。
        targets = await self.refresh()
        # 旧语料父块必须同时落在本次授权目标的父块白名单内。
        legacy_allowed = set()
        # 新父块必须属于本次授权范围中的文档版本。
        version_allowed = set()
        for target in targets:
            if target.legacy:
                legacy_allowed.update(target.parent_ids)
            else:
                version_allowed.add(target.version_id)

        legacy_ids = set(chunk_ids) & legacy_allowed
        async with self.ledger.factory() as db:
            old_rows = []
            if legacy_ids:
                old_stmt = select(ParentChunk).where(ParentChunk.chunk_id.in_(legacy_ids))
                old_rows = (await db.execute(old_stmt)).scalars().all()

            new_rows = []
            if version_allowed and chunk_ids:
                new_stmt = select(VersionParentChunk).where(
                    VersionParentChunk.version_id.in_(version_allowed),
                    VersionParentChunk.chunk_id.in_(chunk_ids),
                )
                new_rows = (await db.execute(new_stmt)).scalars().all()

            data = {row.chunk_id: ParentChunkStore._to_dict(row) for row in old_rows}
            for row in new_rows:
                data[row.chunk_id] = row.payload
            return [data[chunk_id] for chunk_id in chunk_ids if chunk_id in data]


# 根据用户名与可选知识库列表建立授权检索范围。
async def scope_for(username: str, knowledge_base_ids=None) -> RetrievalScope:
    async with document_repository.factory() as db:
        stmt = select(User).where(User.username == username)
        user = (await db.execute(stmt)).scalar_one()
        scope = RetrievalScope(user.id, user.auth_version, knowledge_base_ids)
    await scope.refresh()
    return scope
