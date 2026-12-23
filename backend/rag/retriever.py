"""实现混合召回、统一重排、父块自动合并和查询扩展。"""

import json
from collections import defaultdict
from typing import Any

import requests

from backend.core.config import get_settings
from backend.core.logging import get_logger
from backend.infra.embedding import embedding_service as _embedding_service
from backend.infra.llm import get_chat_model
from backend.infra.milvus import get_milvus_store
from backend.infra.parent_chunks import ParentChunkStore

settings = get_settings()
logger = get_logger(__name__)
RERANK_MODEL = settings.rerank_model
RERANK_BINDING_HOST = settings.rerank_binding_host
RERANK_API_KEY = settings.rerank_api_key.get_secret_value()
AUTO_MERGE_ENABLED = settings.auto_merge_enabled
# 同一父块至少命中多少个子块，才尝试用父块替换。
AUTO_MERGE_THRESHOLD = settings.auto_merge_threshold
# 初次召回的分块层级，默认从第三级叶子分块开始。
LEAF_RETRIEVE_LEVEL = settings.leaf_retrieve_level

# 共享检索适配器与嵌入服务，保持旧语料读写的 BM25 状态一致。
# 旧语料的共享管理器；取得对象时不会立即建立远程连接。
_milvus_manager = get_milvus_store()
_parent_chunk_store = ParentChunkStore()


# 规范化重排服务地址，兼容主机、版本前缀和完整接口地址。
def _get_rerank_endpoint() -> str:
    if not RERANK_BINDING_HOST:
        return ""
    host = RERANK_BINDING_HOST.strip().rstrip("/")
    if host.endswith("/rerank"):
        return host
    return f"{host}/rerank" if host.endswith("/v1") else f"{host}/v1/rerank"


# 按父块聚合命中子块，达到阈值后替换为授权父块并保留最佳排名。
def _merge_to_parent_level(docs: list[dict], threshold: int = 2) -> tuple[list[dict], int]:
    # 1. 按直接父块编号聚合子块，后续按命中数量判断是否合并。
    groups: dict[str, list[dict]] = defaultdict(list)
    for doc in docs:
        parent_id = (doc.get("parent_chunk_id") or "").strip()
        if parent_id:
            groups[parent_id].append(doc)

    # 达到阈值的父块编号；未达到阈值的子块继续保留。
    merge_parent_ids = [
        parent_id for parent_id, children in groups.items() if len(children) >= threshold
    ]
    if not merge_parent_ids:
        return docs, 0

    from backend.rag.context import current_context

    # 2. 优先通过当前请求的授权范围读取父块，避免跨知识库扩展。
    scope = current_context().retrieval_scope
    if scope is not None:
        import asyncio

        parent_docs = asyncio.run(scope.parents(merge_parent_ids))
    else:
        parent_docs = _parent_chunk_store.get_documents_by_ids(merge_parent_ids)
    # 父块编号到内容的映射；循环中继承子块最高得分与最优名次。
    parent_map = {item.get("chunk_id", ""): item for item in parent_docs if item.get("chunk_id")}
    for parent_id, parent in list(parent_map.items()):
        parent = dict(parent)
        children = groups[parent_id]
        for field in ("score", "rerank_score", "rrf_rank"):
            values = [float(child[field]) for child in children if child.get(field) is not None]
            if values:
                parent[field] = int(min(values)) if field == "rrf_rank" else max(values)
        parent["merged_from_children"] = True
        parent["merged_child_count"] = len(children)
        parent_map[parent_id] = parent

    # 3. 用可用父块替换子块，原有遍历顺序决定首次出现的位置。
    merged_docs: list[dict] = []
    merged_count = 0
    for doc in docs:
        parent_id = (doc.get("parent_chunk_id") or "").strip()
        if not parent_id or parent_id not in parent_map:
            merged_docs.append(doc)
            continue
        merged_docs.append(parent_map[parent_id])
        merged_count += 1

    deduped: list[dict] = []
    # 4. 记录已输出的块标识，去掉多个子块指向同一父块产生的重复。
    seen = set()
    for item in merged_docs:
        key = item.get("chunk_id") or (
            item.get("filename"),
            item.get("page_number"),
            item.get("text"),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)

    return deduped, merged_count


# 依次尝试叶子到段落、段落到章节的两级合并，并汇总合并统计。
def _auto_merge_documents(docs: list[dict], top_k: int) -> tuple[list[dict], dict[str, Any]]:
    if not AUTO_MERGE_ENABLED or not docs:
        return docs[:top_k], {
            "auto_merge_enabled": AUTO_MERGE_ENABLED,
            "auto_merge_applied": False,
            "auto_merge_threshold": AUTO_MERGE_THRESHOLD,
            "auto_merge_replaced_chunks": 0,
            "auto_merge_steps": 0,
        }

    merged_docs, merged_count_l3_l2 = _merge_to_parent_level(docs, threshold=AUTO_MERGE_THRESHOLD)
    merged_docs, merged_count_l2_l1 = _merge_to_parent_level(
        merged_docs, threshold=AUTO_MERGE_THRESHOLD
    )

    merged_docs = merged_docs[:top_k]

    # 两级合并实际替换的子块总数，用于前端追踪是否发生合并。
    replaced_count = merged_count_l3_l2 + merged_count_l2_l1
    return merged_docs, {
        "auto_merge_enabled": AUTO_MERGE_ENABLED,
        "auto_merge_applied": replaced_count > 0,
        "auto_merge_threshold": AUTO_MERGE_THRESHOLD,
        "auto_merge_replaced_chunks": replaced_count,
        "auto_merge_steps": int(merged_count_l3_l2 > 0) + int(merged_count_l2_l1 > 0),
    }


# 对统一候选池调用重排服务，失败时保留原召回顺序及错误信息。
def _rerank_documents(
    query: str, docs: list[dict], top_k: int
) -> tuple[list[dict], dict[str, Any]]:
    # 1. 保留融合召回时的原始名次，重排失败时可以原序回退。
    docs_with_rank = [{**doc, "rrf_rank": i} for i, doc in enumerate(docs, 1)]
    # 记录重排是否启用、是否成功、候选数及错误，供评测和前端追踪。
    meta: dict[str, Any] = {
        "rerank_enabled": bool(RERANK_MODEL and RERANK_API_KEY and RERANK_BINDING_HOST),
        "rerank_applied": False,
        "rerank_model": RERANK_MODEL,
        "rerank_endpoint": _get_rerank_endpoint(),
        "rerank_error": None,
        "candidate_count": len(docs_with_rank),
    }
    if not docs_with_rank or not meta["rerank_enabled"]:
        return docs_with_rank[:top_k], meta

    # 2. 将全部候选正文提交给同一次重排，返回数量不超过候选数。
    payload = {
        "model": RERANK_MODEL,
        "query": query,
        "documents": [doc.get("text", "") for doc in docs_with_rank],
        "top_n": min(top_k, len(docs_with_rank)),
        "return_documents": False,
    }

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {RERANK_API_KEY}",
    }
    try:
        response = requests.post(
            meta["rerank_endpoint"],
            headers=headers,
            json=payload,
            timeout=15,
        )
        if response.status_code >= 400:
            meta["rerank_error"] = f"HTTP {response.status_code}: {response.text}"
            return docs_with_rank[:top_k], meta

        # 3. 只接受能映射回原候选下标的结果，并保存重排相关性得分。
        items = response.json().get("results", [])
        reranked = []
        for item in items:
            idx = item.get("index")
            if isinstance(idx, int) and 0 <= idx < len(docs_with_rank):
                doc = dict(docs_with_rank[idx])
                score = item.get("relevance_score")
                if score is not None:
                    doc["rerank_score"] = score
                reranked.append(doc)

        if reranked:
            reranked.sort(key=lambda doc: float(doc.get("rerank_score", 0)), reverse=True)
            meta["rerank_applied"] = True
            return reranked[:top_k], meta

        meta["rerank_error"] = "empty_rerank_results"
        return docs_with_rank[:top_k], meta
    except (requests.RequestException, json.JSONDecodeError, KeyError, ValueError, TypeError) as e:
        meta["rerank_error"] = str(e)
        return docs_with_rank[:top_k], meta


# 获取用于问题抽象与假设文档生成的路由模型。
def _get_stepback_model():
    return get_chat_model("router")


# 将具体问题抽象为通用原理问题，模型不可用时返回空文本。
def _generate_step_back_question(query: str) -> str:
    model = _get_stepback_model()
    if not model:
        return ""
    prompt = (
        "请将用户的具体问题抽象成更高层次、更概括的‘退步问题’，"
        "用于探寻背后的通用原理或核心概念。只输出退步问题一句话，不要解释。\n"
        f"用户问题：{query}"
    )
    try:
        return (model.invoke(prompt).content or "").strip()
    except Exception:
        return ""


# 生成退步问题的简短背景答案，供后续查询扩展使用。
def _answer_step_back_question(step_back_question: str) -> str:
    model = _get_stepback_model()
    if not model or not step_back_question:
        return ""
    prompt = (
        "请简要回答以下退步问题，提供通用原理/背景知识，"
        "控制在120字以内。只输出答案，不要列出推理过程。\n"
        f"退步问题：{step_back_question}"
    )
    try:
        return (model.invoke(prompt).content or "").strip()
    except Exception:
        return ""


# 根据问题生成假设性资料片段，用其语义改善后续召回。
def generate_hypothetical_document(query: str) -> str:
    model = _get_stepback_model()
    if not model:
        return ""
    prompt = (
        "请基于用户问题生成一段‘假设性文档’，内容应像真实资料片段，"
        "用于帮助检索相关信息。文档可以包含合理推测，但需与问题语义相关。"
        "只输出文档正文，不要标题或解释。\n"
        f"用户问题：{query}"
    )
    try:
        return (model.invoke(prompt).content or "").strip()
    except Exception:
        return ""


# 组合原始问题、退步问题和背景答案，形成扩展检索输入。
def step_back_expand(query: str) -> dict:
    step_back_question = _generate_step_back_question(query)
    step_back_answer = _answer_step_back_question(step_back_question)
    if step_back_question or step_back_answer:
        expanded_query = (
            f"{query}\n\n退步问题：{step_back_question}\n退步问题答案：{step_back_answer}"
        )
    else:
        expanded_query = query
    return {
        "step_back_question": step_back_question,
        "step_back_answer": step_back_answer,
        "expanded_query": expanded_query,
    }


# 执行授权范围内或旧语料检索，统一重排后合并父块并返回追踪元数据。
def retrieve_documents(query: str, top_k: int = 5) -> dict[str, Any]:
    # 1. 扩大初始候选池，为重排和父块合并保留足够材料。
    candidate_k = max(top_k * 3, top_k)
    from backend.rag.context import current_context

    # 2. 授权检索范围由当前请求传入；存在时始终走范围内检索。
    scope = current_context().retrieval_scope
    if scope is not None:
        retrieved = scope.retrieve(query, candidate_k)
        # 全量候选参与评分，仅让排名靠前的候选进入父块合并。
        reranked, meta = _rerank_documents(query=query, docs=retrieved, top_k=candidate_k)
        merged, merge_meta = _auto_merge_documents(reranked, top_k)
        meta.update(merge_meta)
        meta.update(
            retrieval_mode="scoped_hybrid",
            candidate_k=candidate_k,
            leaf_retrieve_level=LEAF_RETRIEVE_LEVEL,
        )
        return {"docs": merged, "meta": meta}
    # 3. 无授权适配器的旧评测路径只召回指定叶子层级。
    filter_expr = f"chunk_level == {LEAF_RETRIEVE_LEVEL}"
    # 保留混合召回失败信息，即使降级成功也可追踪原始故障。
    retrieval_error = None
    try:
        dense_embedding = _embedding_service.get_embeddings([query])[0]
        sparse_embedding = _embedding_service.get_sparse_embedding(query)
        # 稀疏向量为空时直接使用密集召回，避免提交无效稀疏查询。
        mode = "hybrid" if sparse_embedding else "dense_only"
        try:
            if sparse_embedding:
                retrieved = _milvus_manager.hybrid_retrieve(
                    dense_embedding=dense_embedding,
                    sparse_embedding=sparse_embedding,
                    top_k=candidate_k,
                    filter_expr=filter_expr,
                )
            else:
                retrieved = _milvus_manager.dense_retrieve(
                    dense_embedding, top_k=candidate_k, filter_expr=filter_expr
                )
        except Exception as exc:
            if not sparse_embedding:
                raise
            logger.exception("Hybrid retrieval failed; retrying dense retrieval")
            retrieval_error = type(exc).__name__
            mode = "dense_fallback"
            retrieved = _milvus_manager.dense_retrieve(
                dense_embedding, top_k=candidate_k, filter_expr=filter_expr
            )
    except Exception as exc:
        logger.exception("Document retrieval failed")
        retrieved = []
        mode = "failed"
        retrieval_error = type(exc).__name__

    reranked, meta = _rerank_documents(query=query, docs=retrieved, top_k=candidate_k)
    try:
        merged, merge_meta = _auto_merge_documents(reranked, top_k)
    except Exception as exc:
        logger.exception("Parent merge failed; preserving ranked leaf documents")
        merged = reranked[:top_k]
        merge_meta = {
            "auto_merge_enabled": AUTO_MERGE_ENABLED,
            "auto_merge_applied": False,
            "auto_merge_threshold": AUTO_MERGE_THRESHOLD,
            "auto_merge_replaced_chunks": 0,
            "auto_merge_steps": 0,
            "auto_merge_error": type(exc).__name__,
        }
    meta.update(merge_meta)
    meta.update(
        retrieval_mode=mode,
        retrieval_error=retrieval_error,
        candidate_k=candidate_k,
        leaf_retrieve_level=LEAF_RETRIEVE_LEVEL,
    )
    return {"docs": merged, "meta": meta}
