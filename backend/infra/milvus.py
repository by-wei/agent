"""Milvus 客户端 - 支持密集向量+稀疏向量混合检索"""

import json
import threading
from functools import lru_cache
from typing import Any, Callable
from uuid import uuid4

from pymilvus import AnnSearchRequest, DataType, MilvusClient, RRFRanker

from backend.core.config import get_settings

# Milvus 单次 query 的 limit 上限（超出会报 invalid max query result window）
QUERY_MAX_LIMIT = 16384


class MilvusManager:
    """Milvus 连接和集合管理 - 支持混合检索"""

    # 读取向量集合配置并初始化客户端占位与连接锁。
    def __init__(self):
        self.host = get_settings().milvus_host
        self.port = get_settings().milvus_port
        self.collection_name = get_settings().milvus_collection
        self.uri = f"http://{self.host}:{self.port}"
        self.client = None
        self._client_lock = threading.RLock()

    # 首次访问时创建独立 Milvus 客户端，并在线程锁下复用。
    def _get_client(self) -> MilvusClient:
        # 首次访问时再创建客户端，避免向量服务暂不可用阻塞应用导入或启动。
        # 延迟创建客户端以避免在Milvus暂时不可用时阻塞应用导入/启动。 懒加载
        with self._client_lock:
            if self.client is None:
                self.client = MilvusClient(
                    uri=self.uri,
                    timeout=get_settings().milvus_timeout_seconds,
                    dedicated=True,
                    alias=f"supermew_{uuid4().hex}",
                )
            return self.client

    # 识别可通过重新建立客户端恢复的通道关闭异常。
    @staticmethod
    def _is_closed_channel_error(exc: Exception) -> bool:
        # 判断异常类型 以及异常信息  -----》从而判断是否可以重连
        message = str(exc).lower()
        closed = "closed channel" in message or "channel closed" in message
        return closed and (isinstance(exc, ValueError) or "cannot invoke rpc" in message)

    # 尽力关闭客户端，避免清理异常掩盖原有错误。
    @staticmethod
    def _close_client(client) -> None:
        close = getattr(client, "close", None)  # 动态获取对象属性
        if not callable(close):  # 判断是不是“可调用对象”,就是是不是一个函数
            return
        try:
            close()
        except Exception:
            pass

    # 仅替换仍对应失败连接的客户端，避免误关其他线程的新连接。
    def _reset_client(self, failed_client=None) -> None:
        with self._client_lock:
            if self.client is None:
                return
            # 多线程--防竟态
            if failed_client is not None and self.client is not failed_client:
                return
            client = self.client
            self.client = None

        self._close_client(client)

    # 关闭当前向量客户端并清空缓存引用。
    def close(self) -> None:
        self._reset_client()

    # 执行向量操作，遇到已关闭通道时重建连接后重试一次。
    def _run_with_reconnect(self, operation: Callable[[MilvusClient], Any]) -> Any:
        client = self._get_client()
        try:
            return operation(client)
        except Exception as exc:
            if not self._is_closed_channel_error(exc):
                raise
            # client是失败的客户端
            self._reset_client(client)
            return operation(self._get_client())

    def init_collection(self, dense_dim: int | None = None):
        """
        初始化 Milvus 集合 - 同时支持密集向量和稀疏向量
        :param dense_dim: 密集向量维度；默认读环境变量 DENSE_EMBEDDING_DIM（本地 BAAI/bge-m3 为 1024）
        """
        if dense_dim is None:
            dense_dim = get_settings().dense_embedding_dim

        # 在指定客户端上检查并创建集合及索引。
        def _init(client: MilvusClient) -> None:
            if not client.has_collection(self.collection_name):
                schema = client.create_schema(auto_id=True, enable_dynamic_field=True)

                # 主键
                schema.add_field("id", DataType.INT64, is_primary=True, auto_id=True)

                # 密集向量（来自 embedding 模型）
                schema.add_field("dense_embedding", DataType.FLOAT_VECTOR, dim=dense_dim)

                # 稀疏向量（来自 BM25）
                schema.add_field("sparse_embedding", DataType.SPARSE_FLOAT_VECTOR)

                # 文本和元数据字段
                schema.add_field("text", DataType.VARCHAR, max_length=2000)
                schema.add_field("filename", DataType.VARCHAR, max_length=255)
                schema.add_field("file_type", DataType.VARCHAR, max_length=50)
                schema.add_field("file_path", DataType.VARCHAR, max_length=1024)
                schema.add_field("page_number", DataType.INT64)
                schema.add_field("chunk_idx", DataType.INT64)

                # Auto-merging 所需层级字段
                schema.add_field("chunk_id", DataType.VARCHAR, max_length=512)
                schema.add_field("parent_chunk_id", DataType.VARCHAR, max_length=512)
                schema.add_field("root_chunk_id", DataType.VARCHAR, max_length=512)
                schema.add_field("chunk_level", DataType.INT64)

                # 为两种向量分别创建索引
                index_params = client.prepare_index_params()

                # 密集向量索引 - 使用 HNSW（更适合混合检索）
                index_params.add_index(
                    field_name="dense_embedding",
                    index_type="HNSW",
                    metric_type="IP",  # 判断向量相似的方法---欧式，内积，余弦相似度
                    params={"M": 16, "efConstruction": 256},
                )

                # 稀疏向量索引
                """
                稀疏向量只有少量维度非零
                {
                    3: 0.8,
                    25: 1.2,
                    109: 0.5
                }
    
                """
                index_params.add_index(
                    field_name="sparse_embedding",
                    index_type="SPARSE_INVERTED_INDEX",  # 倒排索引
                    metric_type="IP",
                    params={
                        "drop_ratio_build": 0.2
                    },  # 建索引时忽略最弱的20%特征，换取更小索引和更快搜索。
                )

                client.create_collection(
                    collection_name=self.collection_name, schema=schema, index_params=index_params
                )

        self._run_with_reconnect(_init)

    def insert(self, data: list[dict]):
        """插入数据到 Milvus"""
        return self._run_with_reconnect(lambda client: client.insert(self.collection_name, data))

    def query(
        self,
        filter_expr: str = "",
        output_fields: list[str] = None,
        limit: int = 10000,
        offset: int = 0,
    ):
        """查询数据。limit 不宜超过 QUERY_MAX_LIMIT。"""
        return self._run_with_reconnect(
            lambda client: client.query(
                collection_name=self.collection_name,
                filter=filter_expr,
                output_fields=output_fields or ["filename", "file_type"],
                limit=min(limit, QUERY_MAX_LIMIT),
                offset=offset,
                consistency_level="Strong",
            )
        )

    def query_all(self, filter_expr: str = "", output_fields: list[str] | None = None) -> list:
        """分页拉取匹配 filter 的全部行，避免单次 limit 超过服务端窗口。"""
        fields = output_fields or ["filename", "file_type"]

        # 持续读取查询批次并汇总，在结束或异常时释放迭代器。
        def collect(client):
            iterator = client.query_iterator(
                collection_name=self.collection_name,
                filter=filter_expr,
                output_fields=fields,
                batch_size=1000,
                consistency_level="Strong",
            )
            try:
                out = []
                while True:
                    batch = iterator.next()
                    if not batch:
                        break
                    out.extend(batch)
                return out
            finally:
                iterator.close()

        return self._run_with_reconnect(collect)

    def get_chunks_by_ids(self, chunk_ids: list[str]) -> list[dict]:
        """根据 chunk_id 批量查询分块（用于 Auto-merging 拉取父块）"""
        ids = [item for item in chunk_ids if item]
        if not ids:
            return []
        # 因为 Milvus filter 里：字符串必须加引号。
        filter_expr = f"chunk_id in {json.dumps(ids, ensure_ascii=False)}"
        return self.query_all(
            filter_expr=filter_expr,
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
            ],
        )

    """
    RRF不比较 score，只比较排名；谁在多个检索器里排得靠前，谁最终排名高。
    
    """

    def hybrid_retrieve(
        self,
        dense_embedding: list[float],
        sparse_embedding: dict,
        top_k: int = 5,
        rrf_k: int = 60,  # 可调节
        filter_expr: str = "",
    ) -> list[dict]:
        """
        混合检索 - 使用 RRF 融合密集向量和稀疏向量的检索结果

        :param dense_embedding: 密集向量
        :param sparse_embedding: 稀疏向量 {index: value, ...}
        :param top_k: 返回结果数量
        :param rrf_k: RRF 算法参数 k，默认60
        :return: 检索结果列表
        """
        if not sparse_embedding:
            return self.dense_retrieve(dense_embedding, top_k=top_k, filter_expr=filter_expr)
        output_fields = [
            "text",
            "filename",
            "file_type",
            "page_number",
            "chunk_id",
            "parent_chunk_id",
            "root_chunk_id",
            "chunk_level",
            "chunk_idx",
        ]

        # 密集向量搜索请求
        dense_search = AnnSearchRequest(
            data=[dense_embedding],
            anns_field="dense_embedding",
            param={"metric_type": "IP", "params": {"ef": 64}},
            limit=top_k * 2,  # 多取一些用于融合
            expr=filter_expr,
        )

        # 稀疏向量搜索请求
        sparse_search = AnnSearchRequest(
            data=[sparse_embedding],
            anns_field="sparse_embedding",
            param={"metric_type": "IP", "params": {"drop_ratio_search": 0.2}},
            limit=top_k * 2,
            expr=filter_expr,
        )

        # 使用 RRF 排序算法融合结果
        reranker = RRFRanker(k=rrf_k)

        results = self._run_with_reconnect(
            lambda client: client.hybrid_search(
                collection_name=self.collection_name,
                reqs=[dense_search, sparse_search],
                ranker=reranker,
                limit=top_k,
                output_fields=output_fields,
                consistency_level="Strong",
            )
        )

        # 格式化返回结果
        formatted_results = []
        for hits in results:
            for hit in hits:
                entity = hit.get("entity") or hit
                formatted_results.append(
                    {
                        "id": hit.get("id"),
                        "text": entity.get("text", ""),
                        "filename": entity.get("filename", ""),
                        "file_type": entity.get("file_type", ""),
                        "page_number": entity.get("page_number", 0),
                        "chunk_id": entity.get("chunk_id", ""),
                        "parent_chunk_id": entity.get("parent_chunk_id", ""),
                        "root_chunk_id": entity.get("root_chunk_id", ""),
                        "chunk_level": entity.get("chunk_level", 0),
                        "chunk_idx": entity.get("chunk_idx", 0),
                        "score": hit.get("distance", 0.0),
                    }
                )

        return formatted_results

    def dense_retrieve(
        self, dense_embedding: list[float], top_k: int = 5, filter_expr: str = ""
    ) -> list[dict]:
        """
        仅使用密集向量检索（降级模式，用于稀疏向量不可用时）
        """
        results = self._run_with_reconnect(
            lambda client: client.search(
                collection_name=self.collection_name,
                data=[dense_embedding],
                anns_field="dense_embedding",
                search_params={"metric_type": "IP", "params": {"ef": 64}},
                limit=top_k,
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
                ],
                filter=filter_expr,
                consistency_level="Strong",
            )
        )

        formatted_results = []
        for hits in results:
            for hit in hits:
                formatted_results.append(
                    {
                        "id": hit.get("id"),
                        "text": hit.get("entity", {}).get("text", ""),
                        "filename": hit.get("entity", {}).get("filename", ""),
                        "file_type": hit.get("entity", {}).get("file_type", ""),
                        "page_number": hit.get("entity", {}).get("page_number", 0),
                        "chunk_id": hit.get("entity", {}).get("chunk_id", ""),
                        "parent_chunk_id": hit.get("entity", {}).get("parent_chunk_id", ""),
                        "root_chunk_id": hit.get("entity", {}).get("root_chunk_id", ""),
                        "chunk_level": hit.get("entity", {}).get("chunk_level", 0),
                        "chunk_idx": hit.get("entity", {}).get("chunk_idx", 0),
                        "score": hit.get("distance", 0.0),
                    }
                )

        return formatted_results

    def delete(self, filter_expr: str):
        """删除数据"""
        return self._run_with_reconnect(
            lambda client: client.delete(collection_name=self.collection_name, filter=filter_expr)
        )

    def has_collection(self) -> bool:
        """检查集合是否存在"""
        return self._run_with_reconnect(lambda client: client.has_collection(self.collection_name))

    def drop_collection(self):
        """删除集合（用于重建 schema）"""

        # 检查集合存在后执行删除。
        def _drop(client: MilvusClient) -> None:
            if client.has_collection(self.collection_name):
                client.drop_collection(self.collection_name)

        self._run_with_reconnect(_drop)


# 返回进程内缓存的旧向量存储管理器。
@lru_cache(maxsize=1)
def get_milvus_store() -> MilvusManager:
    return MilvusManager()
