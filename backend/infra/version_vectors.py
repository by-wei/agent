"""管理独立的文档版本向量集合，按授权版本检索并隔离旧评测集合。"""

import json
from functools import lru_cache

from pymilvus import AnnSearchRequest, DataType, Function, FunctionType, RRFRanker

from backend.core.config import get_settings
from backend.infra.milvus import MilvusManager


class VersionVectorStore(MilvusManager):
    # 选择独立版本集合，并检查其未与旧评测集合重名。
    def __init__(self):
        super().__init__()
        self.collection_name = get_settings().version_collection
        if self.collection_name == get_settings().milvus_collection:
            raise RuntimeError(
                "Version index must be separate from the legacy evaluation collection"
            )

    # 按需建立版本集合，使用服务端 BM25 维护稀疏索引。
    def init_collection(self, dense_dim=None):
        # 在目标客户端创建版本字段、文本分析器与两类向量索引。
        def initialize(client):
            if client.has_collection(self.collection_name):
                return
            schema = client.create_schema(auto_id=False, enable_dynamic_field=True)
            schema.add_field("id", DataType.VARCHAR, max_length=64, is_primary=True)
            schema.add_field(
                "dense_embedding",
                DataType.FLOAT_VECTOR,
                dim=dense_dim or get_settings().dense_embedding_dim,
            )
            schema.add_field("sparse_embedding", DataType.SPARSE_FLOAT_VECTOR)
            schema.add_field(
                "text",
                DataType.VARCHAR,
                max_length=12000,
                enable_analyzer=True,
                analyzer_params={"type": "chinese"},
            )
            for name, length in [
                ("filename", 255),
                ("file_type", 50),
                ("file_path", 1024),
                ("chunk_id", 64),
                ("parent_chunk_id", 64),
                ("root_chunk_id", 64),
                ("document_version_id", 64),
                ("knowledge_base_id", 64),
                ("document_id", 64),
                ("content_sha256", 64),
            ]:
                schema.add_field(name, DataType.VARCHAR, max_length=length)
            for name in ["page_number", "chunk_idx", "chunk_level"]:
                schema.add_field(name, DataType.INT64)
            schema.add_function(
                Function(
                    name="document_bm25",
                    input_field_names=["text"],
                    output_field_names=["sparse_embedding"],
                    function_type=FunctionType.BM25,
                )
            )
            indexes = client.prepare_index_params()
            indexes.add_index(
                field_name="dense_embedding",
                index_type="HNSW",
                metric_type="IP",
                params={"M": 16, "efConstruction": 256},
            )
            indexes.add_index(
                field_name="sparse_embedding",
                index_type="SPARSE_INVERTED_INDEX",
                metric_type="BM25",
            )
            client.create_collection(
                collection_name=self.collection_name,
                schema=schema,
                index_params=indexes,
                consistency_level="Strong",
            )

        self._run_with_reconnect(initialize)

    # 将版本编号编码为安全的标量过滤表达式。
    @staticmethod
    def version_filter(version_id):
        return "document_version_id == " + json.dumps(version_id, ensure_ascii=False)

    # 将分块与密集向量严格对齐后按稳定编号执行幂等写入。
    def write(self, docs, embeddings):
        rows = [
            {**doc, "id": doc["chunk_id"], "dense_embedding": dense}
            for doc, dense in zip(docs, embeddings, strict=True)
        ]
        return self._run_with_reconnect(
            lambda client: client.upsert(collection_name=self.collection_name, data=rows)
        )

    # 仅删除指定文档版本的向量数据。
    def remove_version(self, version_id):
        if not self.has_collection():
            return
        self.delete(self.version_filter(version_id))

    # 将单版本查询委托给统一的多版本检索逻辑。
    def search_version(self, target, query, dense, limit):
        return self.search_versions([target], query, dense, limit)

    def search_versions(self, targets, query, dense, limit):
        """在同一集合中统一检索全部授权版本，并复核结果的知识库与版本组合。"""
        targets = tuple(targets)
        if not targets:
            return []
        collections = {target.collection for target in targets}
        if len(collections) != 1:
            raise ValueError("A hybrid search must target exactly one collection")
        collection = collections.pop()
        # 知识库到授权版本集合的映射，防止任意知识库与版本交叉组合。
        versions_by_base = {}
        for target in targets:
            versions_by_base.setdefault(target.knowledge_base_id, set()).add(target.version_id)
        clauses = [
            "(knowledge_base_id == "
            + json.dumps(kb_id, ensure_ascii=False)
            + " and document_version_id in "
            + json.dumps(sorted(version_ids), ensure_ascii=False)
            + ")"
            for kb_id, version_ids in sorted(versions_by_base.items())
        ]
        # 两路召回使用完全相同的授权过滤，并且只召回叶子分块。
        scope = "(" + " or ".join(clauses) + ") and chunk_level == 3"
        # 密集语义召回与服务端 BM25 召回交由同一次融合排名。
        requests = [
            AnnSearchRequest(
                data=[dense],
                anns_field="dense_embedding",
                param={"metric_type": "IP", "params": {"ef": max(64, limit * 2)}},
                limit=limit * 2,
                expr=scope,
            ),
            AnnSearchRequest(
                data=[query],
                anns_field="sparse_embedding",
                param={"metric_type": "BM25", "params": {}},
                limit=limit * 2,
                expr=scope,
            ),
        ]
        results = self._run_with_reconnect(
            lambda client: client.hybrid_search(
                collection_name=collection,
                reqs=requests,
                ranker=RRFRanker(),
                limit=limit,
                output_fields=[
                    "text",
                    "filename",
                    "file_type",
                    "page_number",
                    "chunk_id",
                    "parent_chunk_id",
                    "root_chunk_id",
                    "chunk_level",
                    "chunk_idx",
                    "document_version_id",
                    "knowledge_base_id",
                    "content_sha256",
                ],
                consistency_level="Strong",
            )
        )
        rows = []
        # 收到结果后再次检查知识库与版本配对，不只信任服务端过滤。
        allowed = {(target.version_id, target.knowledge_base_id) for target in targets}
        for hits in results:
            for hit in hits:
                payload = dict(hit.get("entity") or hit)
                if (
                    payload.get("document_version_id"),
                    payload.get("knowledge_base_id"),
                ) not in allowed or payload.get("chunk_level") != 3:
                    continue
                payload["id"] = hit.get("id")
                payload["score"] = hit.get("distance", 0)
                rows.append(payload)
        return rows


# 返回进程内缓存的独立版本向量存储。
@lru_cache(maxsize=1)
def get_version_store():
    return VersionVectorStore()
