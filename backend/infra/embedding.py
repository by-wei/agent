"""文本向量化服务 - 支持密集向量和稀疏向量（BM25），词表与 df 持久化 + 增量更新"""

import json
import math
import re
import threading
from collections import Counter
from pathlib import Path

from backend.core.config import get_settings


# 首次需要密集向量时加载本地嵌入模型并启用向量归一化。
def _create_dense_embedder():
    # 将重型模型依赖延后到首次使用时导入，避免影响应用导入与进程环境。
    from langchain_huggingface import HuggingFaceEmbeddings

    settings = get_settings()
    return HuggingFaceEmbeddings(
        model_name=settings.embedding_model,
        cache_folder=str(settings.model_cache_dir / "hub"),
        model_kwargs={
            "device": settings.embedding_device,
            "local_files_only": settings.embedding_local_files_only,
        },
        encode_kwargs={"normalize_embeddings": True},
    )


class EmbeddingService:
    """文本向量化服务 - 密集向量本地模型 + BM25 稀疏向量（持久化统计）"""

    # 初始化模型占位、并发锁与 BM25 统计，并读取已有状态文件。
    def __init__(self, state_path: Path | str | None = None):
        self._embedder = None
        # BM25 状态路径可被评测注入，正式服务默认使用集中配置。
        self._state_path = Path(state_path or get_settings().bm25_state_path)
        # 共同保护模型首次加载与 BM25 统计的读写。
        self._lock = threading.Lock()

        # BM25 参数
        # 较高的 k1 值意味着词频对评分的影响更大：1.2~2之间
        # 文档长度对评分的影响的参数 通常为0.75
        self.k1 = 1.5
        self.b = 0.75

        # 词元到稀疏向量维度的稳定映射，已有维度不会因删除语料而回收。
        self._vocab: dict[str, int] = {}
        # 下一次分配的新词元维度编号。
        self._vocab_counter = 0
        # 每个词元出现于多少篇分块文档，而不是总出现次数。
        self._doc_freq: Counter[str] = Counter()
        # 参与 BM25 统计的分块文档总数。
        self._total_docs = 0
        # 所有统计文档的词元长度之和，用于计算平均长度。
        self._sum_token_len = 0
        # 长度归一化使用的平均文档长度；空语料时取安全默认值。
        self._avg_doc_len = 1.0

        self._load_state()

    # 通过锁保护首次模型加载，后续请求复用同一嵌入器。
    def _get_embedder(self):
        if self._embedder is None:
            with self._lock:
                if self._embedder is None:
                    self._embedder = _create_dense_embedder()
        return self._embedder

    # 根据文档总数和词元总长度更新平均文档长度。
    def _recompute_avg_len(self) -> None:
        self._avg_doc_len = self._sum_token_len / self._total_docs if self._total_docs > 0 else 1.0

    # 读取受支持版本的 BM25 状态，恢复词表、文档频率和长度统计。
    def _load_state(self) -> None:
        path = self._state_path
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        if raw.get("version") != 1:
            return
        self._vocab = {str(k): int(v) for k, v in raw.get("vocab", {}).items()}
        self._doc_freq = Counter({str(k): int(v) for k, v in raw.get("doc_freq", {}).items()})
        self._total_docs = int(raw.get("total_docs", 0))
        self._sum_token_len = int(raw.get("sum_token_len", 0))
        if self._vocab:
            self._vocab_counter = max(self._vocab.values()) + 1
        else:
            self._vocab_counter = 0
        self._recompute_avg_len()

    # 将语料统计写入临时文件后原子替换；调用方负责持有统计锁。
    def _persist_unlocked(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "total_docs": self._total_docs,
            "sum_token_len": self._sum_token_len,
            "vocab": self._vocab,
            "doc_freq": dict(self._doc_freq),
        }
        # 先写入临时文件，再覆盖原文件
        # 好处：如果写入过程中程序崩溃，原文件不会被破坏。
        # 保证 原子性写入（要么写完，要么不改原文件）
        tmp = self._state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._state_path)

    # 未启用的示例代码：def _persist(self) -> None:
    # 未启用的示例代码：with self._lock:
    # 未启用的示例代码：self._persist_unlocked()

    def increment_add_documents(self, texts: list[str]) -> None:
        """
        将每个 text 视为 BM25 中的一篇文档（与当前 chunk 写入粒度一致），增量更新 N / df / 长度和。
        """
        if not texts:
            return
        with self._lock:
            for text in texts:
                tokens = self.tokenize(text)
                doc_len = len(tokens)
                self._sum_token_len += doc_len
                self._total_docs += 1
                for token in set(tokens):
                    # 为新词元分配稳定的稀疏向量维度。
                    if token not in self._vocab:
                        # 添加并更新索引
                        self._vocab[token] = self._vocab_counter
                        self._vocab_counter += 1
                    # 累加包含该词元的文档数，每篇文档只统计一次。
                    self._doc_freq[token] += 1
            self._recompute_avg_len()
            self._persist_unlocked()

    def increment_remove_documents(self, texts: list[str]) -> None:
        """
        从语料统计中移除与 increment_add_documents 对称的文档集合（如删除某文件的全部 chunk 文本）。
        词表索引不回收，避免与 Milvus 中仍可能存在的旧稀疏向量维度冲突。
        """
        if not texts:
            return
        with self._lock:
            for text in texts:
                tokens = self.tokenize(text)
                doc_len = len(tokens)
                self._sum_token_len = max(0, self._sum_token_len - doc_len)
                self._total_docs = max(0, self._total_docs - 1)
                for token in set(tokens):
                    if token not in self._doc_freq:
                        continue
                    self._doc_freq[token] -= 1
                    if self._doc_freq[token] <= 0:
                        del self._doc_freq[token]
            self._recompute_avg_len()
            # 重新写入到json文件中
            self._persist_unlocked()

    # 批量生成密集向量，并为模型调用失败补充明确错误信息。
    def get_embeddings(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            return self._get_embedder().embed_documents(texts)
        except Exception as e:
            raise Exception(f"本地嵌入模型调用失败: {str(e)}") from e

    def tokenize(self, text: str) -> list[str]:
        """文本token化
        中文是一个字作为一个token
        英文是一个单词作为一个token
        """
        text = text.lower()
        tokens = []
        # 匹配中文字符
        chinese_pattern = re.compile(r"[\u4e00-\u9fff]")
        # 匹配连续英文字符
        english_pattern = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")
        i = 0  # 采用索引的好处就是避免一个单词被拆分为多个字母作为token
        while i < len(text):
            char = text[i]
            if chinese_pattern.match(char):
                tokens.append(char)
                i += 1
            elif english_pattern.match(char):
                match = english_pattern.match(text[i:])
                if match:
                    tokens.append(match.group())
                    i += len(match.group())
            else:
                i += 1
        return tokens

    def _sparse_vector_for_text_unlocked(self, text: str) -> dict:
        """生成BM25稀疏向量"""
        tokens = self.tokenize(text)
        # 得到整个文本的长度
        doc_len = len(tokens)
        # 字典化，统计每个token出现的次数
        # 当前文本内部的词频，与全语料的文档频率分别计算。
        tf = Counter(tokens)
        sparse_vector: dict[int, float] = {}
        # 参与统计的文档总数，读取时不更新任何语料统计。
        n = max(self._total_docs, 0)
        # 用于长度归一化的平均值，下限为一以避免除零。
        avg = max(self._avg_doc_len, 1.0)

        for token, freq in tf.items():
            if token not in self._vocab:
                continue

            idx = self._vocab[token]
            df = self._doc_freq.get(token, 0)
            # 计算IDF 衡量某个词在语料库里的“稀有程度”，值越大表示词元越稀有
            if df == 0:
                idf = math.log((n + 1) / 1)
            else:
                idf = math.log((n - df + 0.5) / (df + 0.5) + 1)

            # BM25得分计算公式
            numerator = freq * (self.k1 + 1)
            denominator = freq + self.k1 * (1 - self.b + self.b * doc_len / avg)
            score = idf * numerator / denominator
            if score > 0:
                sparse_vector[idx] = float(score)

        return sparse_vector

    # 在统计锁保护下生成单条文本的稀疏向量。
    def get_sparse_embedding(self, text: str) -> dict:
        with self._lock:
            return self._sparse_vector_for_text_unlocked(text)

    # 在同一统计快照下批量生成稀疏向量。
    def get_sparse_embeddings(self, texts: list[str]) -> list[dict]:
        if not texts:
            return []
        with self._lock:
            return [self._sparse_vector_for_text_unlocked(text) for text in texts]

    # 返回同一批文本对应的密集向量和稀疏向量。
    def get_all_embeddings(self, texts: list[str]) -> tuple[list[list[float]], list[dict]]:
        dense_embeddings = self.get_embeddings(texts)
        sparse_embeddings = self.get_sparse_embeddings(texts)
        return dense_embeddings, sparse_embeddings


# 全进程唯一实例：写入与检索共用同一份 BM25 持久化状态
embedding_service = EmbeddingService()
