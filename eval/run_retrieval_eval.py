"""混合检索基线及共享候选池的 Reranker 对照：Hit@K、MRR@K、chunk 级 Recall@K。

示例：
    uv run python  eval/run_retrieval_eval.py --question-id q001
    uv run python  eval/run_retrieval_eval.py --candidate-k 20 --k 5
    uv run python  eval/run_retrieval_eval.py --compare-rerank --candidate-k 20 --k 5
"""

import argparse
import hashlib
import json
import math
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def calculate_metrics(retrieved_ids, relevant_ids, k):
    """排名保留原始位置；Recall 对重复 ID 去重，按金标 chunk 计数。"""
    if k <= 0:
        raise ValueError("K 必须大于 0")
    relevant = set(relevant_ids)
    if not relevant:
        raise ValueError("有答案的检索题必须标注至少一个正确 chunk_id")
    top_ids = retrieved_ids[:k]
    matched = set(top_ids) & relevant
    first_rank = next((rank for rank, value in enumerate(top_ids, 1) if value in relevant), None)
    return {
        "hit_at_k": float(bool(matched)),
        "reciprocal_rank_at_k": 1.0 / first_rank if first_rank is not None else 0.0,
        "recall_at_k": len(matched) / len(relevant),
        "first_relevant_rank": first_rank,
        "matched_chunk_ids": sorted(matched),
        "missing_chunk_ids": sorted(relevant - matched),
    }


def summarize(results):
    """逐题取平均；失败请求按零分计入分母，并单独报告失败数量。"""
    if not results:
        raise ValueError("没有可汇总的评测结果")
    total = len(results)
    return {
        "question_count": total,
        "failed_count": sum(row["status"] == "error" for row in results),
        "hit_at_k": sum(row["metrics"]["hit_at_k"] for row in results) / total,
        "mrr_at_k": sum(row["metrics"]["reciprocal_rank_at_k"] for row in results) / total,
        "recall_at_k": sum(row["metrics"]["recall_at_k"] for row in results) / total,
    }


# 计算重排后相对于基线的各项指标变化。
def metric_delta(baseline, reranked):
    return {key: reranked[key] - baseline[key] for key in ("hit_at_k", "mrr_at_k", "recall_at_k")}


def rerank_candidates(question, candidates, k, rerank_fn):
    """严格校验重排结果，禁止把接口失败后的原序回退作为实验结果。"""
    if not candidates:
        raise RuntimeError("候选池为空，无法执行重排")
    ranked, meta = rerank_fn(query=question, docs=candidates, top_k=k)
    if meta.get("rerank_error"):
        raise RuntimeError(f"重排接口失败：{meta['rerank_error']}")
    if not meta.get("rerank_enabled") or not meta.get("rerank_applied"):
        raise RuntimeError("重排接口未实际执行，请检查 RERANK 配置")
    if len(ranked) != min(k, len(candidates)):
        raise RuntimeError("重排返回数量与请求不符")
    candidate_map = {doc["chunk_id"]: doc for doc in candidates}
    seen = set()
    for doc in ranked:
        chunk_id = doc.get("chunk_id")
        if chunk_id not in candidate_map or chunk_id in seen:
            raise RuntimeError("重排返回了候选池以外的分块，或重复分块")
        if doc.get("text") != candidate_map[chunk_id]["text"]:
            raise RuntimeError("重排返回的分块正文与候选池不一致")
        score = doc.get("rerank_score")
        if (
            not isinstance(score, (int, float))
            or isinstance(score, bool)
            or not math.isfinite(score)
        ):
            raise RuntimeError("重排结果缺少有效的相关性分数")
        seen.add(chunk_id)
    return sorted(ranked, key=lambda doc: doc["rerank_score"], reverse=True), meta


# 将评测路径解析为仓库根目录下的绝对路径。
def resolve_path(value):
    path = Path(value)
    return path if path.is_absolute() else PROJECT_ROOT / path


# 对语料快照的稳定内容计算摘要，识别评测证据漂移。
def corpus_digest(rows):
    # 重新入库会改变 Milvus 自动生成的主键；标注使用稳定的逻辑 chunk_id。
    logical_rows = [{key: value for key, value in row.items() if key != "id"} for row in rows]
    ordered = sorted(logical_rows, key=lambda row: row["chunk_id"])
    payload = json.dumps(ordered, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_evidence_groups(item, by_id):
    """带原文标注时，核对证据确实位于所标记的分块中。"""
    if "evidence_groups" not in item:
        return
    groups = item["evidence_groups"]
    if not isinstance(groups, list) or not groups:
        raise ValueError(f"{item['id']} 的 evidence_groups 必须是非空数组")
    labeled = set()
    for group in groups:
        if not isinstance(group, dict):
            raise ValueError(f"{item['id']} 的证据组格式错误")
        ids, quote = group.get("chunk_ids"), group.get("quote")
        if not isinstance(ids, list) or not ids or not isinstance(quote, str) or not quote.strip():
            raise ValueError(f"{item['id']} 的证据组缺少 chunk_ids 或 quote")
        for chunk_id in ids:
            if not isinstance(chunk_id, str) or chunk_id not in by_id:
                raise ValueError(f"{item['id']} 的证据编号不在快照中：{chunk_id}")
            if quote not in by_id[chunk_id]["text"]:
                raise ValueError(f"{item['id']} 的证据原文不在标注分块 {chunk_id} 中")
            labeled.add(chunk_id)
    if labeled != set(item["relevant_chunk_ids"]):
        raise ValueError(f"{item['id']} 的证据组与 relevant_chunk_ids 不一致")


# 查找与数据集同目录同名的 .meta.json 标注文件。
def default_meta_path(dataset_path):
    candidate = dataset_path.with_suffix(".meta.json")
    return candidate if candidate != dataset_path and candidate.is_file() else None


# 按题目编号合并配套 .meta.json 中的题型与证据组标注，并校验哈希与编号一致。
def merge_meta_annotations(dataset, dataset_bytes, meta_path):
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise ValueError("元数据文件必须是 JSON 对象")
    expected_sha = meta.get("dataset_sha256")
    actual_sha = hashlib.sha256(dataset_bytes).hexdigest()
    if expected_sha and expected_sha != actual_sha:
        raise ValueError("元数据文件与数据集哈希不一致，请核对文件")
    annotations = meta.get("annotations")
    if annotations is None:
        return dataset, False
    if not isinstance(annotations, list) or not annotations:
        raise ValueError("元数据文件中的 annotations 必须是非空数组")
    by_id = {}
    for entry in annotations:
        if not isinstance(entry, dict):
            raise ValueError("元数据 annotations 条目必须是 JSON 对象")
        item_id = entry.get("id")
        if not isinstance(item_id, str) or not item_id or item_id in by_id:
            raise ValueError("元数据 annotations 中的 id 必须是唯一的非空字符串")
        by_id[item_id] = entry
    dataset_ids = {item.get("id") for item in dataset}
    if set(by_id) != dataset_ids:
        raise ValueError("元数据 annotations 的题目编号与数据集不一致")
    merged = []
    for item in dataset:
        entry = by_id[item["id"]]
        combined = dict(item)
        for field in ("query_type", "evidence_groups"):
            if field not in entry or entry[field] is None:
                continue
            if field in combined and combined[field] != entry[field]:
                raise ValueError(f"{item['id']} 的 {field} 与元数据文件不一致")
            combined[field] = entry[field]
        merged.append(combined)
    return merged, True


# 加载数据集和语料快照，校验标注与分块编号的一致性。
def load_inputs(dataset_path, snapshot_path, meta_path=None):
    dataset_bytes = dataset_path.read_bytes()
    dataset = json.loads(dataset_bytes.decode("utf-8"))
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    if not isinstance(dataset, list) or not dataset:
        raise ValueError("评测集必须是非空 JSON 数组")
    if not isinstance(snapshot, list) or not snapshot:
        raise ValueError("分块快照必须是非空 JSON 数组")
    by_id = {row["chunk_id"]: row for row in snapshot}
    if len(by_id) != len(snapshot):
        raise ValueError("分块快照存在重复 chunk_id，请先检查入库数据")
    seen = set()
    for item in dataset:
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id or item_id in seen:
            raise ValueError("题目 id 必须是唯一的非空字符串")
        seen.add(item_id)
    resolved_meta = meta_path if meta_path is not None else default_meta_path(dataset_path)
    if resolved_meta is not None:
        dataset, _ = merge_meta_annotations(dataset, dataset_bytes, resolved_meta)
    for item in dataset:
        item_id = item["id"]
        if not isinstance(item.get("question"), str) or not item["question"].strip():
            raise ValueError(f"{item_id} 的 question 为空")
        relevant = item.get("relevant_chunk_ids")
        if not isinstance(relevant, list) or not relevant:
            raise ValueError(f"{item_id} 缺少 relevant_chunk_ids")
        if any(not isinstance(value, str) or not value for value in relevant):
            raise ValueError(f"{item_id} 的标注必须是非空 chunk_id 字符串")
        if len(set(relevant)) != len(relevant):
            raise ValueError(f"{item_id} 的标注存在重复 chunk_id")
        for chunk_id in relevant:
            if chunk_id not in by_id or by_id[chunk_id].get("chunk_level") != 3:
                raise ValueError(f"{item_id} 的标注不在叶子分块快照中：{chunk_id}")
        validate_evidence_groups(item, by_id)
    return dataset, snapshot


# 定位证据并生成分块预览，便于人工核对命中内容。
def format_chunk_preview(doc, matched, evidence_groups=None):
    text = doc.get("text", "")
    if matched:
        quotes = [
            group["quote"]
            for group in (evidence_groups or [])
            if doc["chunk_id"] in group.get("chunk_ids", [])
            and group.get("quote")
            and group["quote"] in text
        ]
        if quotes:
            return "命中依据：" + " | ".join(dict.fromkeys(quotes))
        # 精简标注只有 ID 时，展示命中块完整正文，避免遗漏位于块末尾的依据。
        return "完整正文：" + text.replace("\n", " ")
    return "正文预览：" + text.replace("\n", " ")[:55]


# 输出单题基线、重排指标和相关分块预览。
def print_result(result, k, evidence_groups=None):
    metrics = result["metrics"]
    print(f"\n[{result['id']}] {result['question']}", flush=True)
    print("  正确编号：" + ", ".join(result["relevant_chunk_ids"]))
    for rank, doc in enumerate(result["retrieved_chunks"], 1):
        matched = doc["chunk_id"] in result["relevant_chunk_ids"]
        marker = "命中" if matched else "----"
        preview = format_chunk_preview(doc, matched, evidence_groups)
        print(f"  {rank}. [{marker}] {doc['chunk_id']}  {preview}")
    if result.get("error"):
        print(f"  请求失败：{result['error']}")
    first_rank = metrics["first_relevant_rank"] or "未命中"
    print(
        f"  首个命中排名：{first_rank}；命中 {len(metrics['matched_chunk_ids'])}/{len(result['relevant_chunk_ids'])} 个正确分块"
    )
    print(
        f"  Hit@{k}={metrics['hit_at_k']:.0f}  RR@{k}={metrics['reciprocal_rank_at_k']:.4f}  Recall@{k}={metrics['recall_at_k']:.2%}",
        flush=True,
    )


# 打印整轮评测的汇总指标与变化。
def print_summary(label, summary, k):
    print(f"\n{label}：{summary['question_count']} 题，失败 {summary['failed_count']} 题")
    print(f"  Hit@{k}:    {summary['hit_at_k']:.2%}")
    print(f"  MRR@{k}:    {summary['mrr_at_k']:.4f}")
    print(f"  Recall@{k}: {summary['recall_at_k']:.2%}", flush=True)


# 用临时 BM25 状态构建共享候选池，运行基线与重排并保存结果。
def run(args):
    from pymilvus import MilvusClient

    from backend.core.config import get_settings
    from backend.infra.milvus import MilvusManager
    from eval.export_chunks import export_chunks

    settings = get_settings()
    rerank_fn = None
    if args.compare_rerank:
        for name in ("RERANK_MODEL", "RERANK_BINDING_HOST", "RERANK_API_KEY"):
            field = getattr(settings, name.lower())
            value = (
                field.get_secret_value() if hasattr(field, "get_secret_value") else field
            ).strip()
            if not value or value.lower().startswith(("your_", "your-", "https://your-")):
                raise ValueError(f"{name} 未填写或仍为占位值")
        from backend.rag.retriever import _rerank_documents

        rerank_fn = _rerank_documents
    dataset_path = resolve_path(args.dataset)
    snapshot_path = resolve_path(args.snapshot)
    meta_path = resolve_path(args.meta) if args.meta else default_meta_path(dataset_path)
    dataset, snapshot = load_inputs(dataset_path, snapshot_path, meta_path=meta_path)
    snapshot_by_id = {row["chunk_id"]: row for row in snapshot}
    if args.question_id:
        dataset = [item for item in dataset if item["id"] == args.question_id]
        if not dataset:
            raise ValueError(f"找不到题目 {args.question_id}")

    manager = MilvusManager()
    # 候选预算始终由 --candidate-k 决定，重排开关只控制候选池之后的处理。
    candidate_k = args.candidate_k
    client = MilvusClient(uri=manager.uri, timeout=10)
    manager.client = client
    try:
        live = export_chunks(client, manager.collection_name)
        if corpus_digest(live) != corpus_digest(snapshot):
            raise ValueError("当前 Milvus 叶子分块与快照不一致，请先重新导出并核对题目标签")
        print(f"第 1 步：语料核对通过，{len(live)} 个叶子分块与快照一致。", flush=True)

        state_path = settings.bm25_state_path
        state_bytes = state_path.read_bytes()
        state = json.loads(state_bytes)
        if state.get("version") != 1 or not state.get("vocab") or state.get("total_docs", 0) <= 0:
            raise ValueError("BM25 统计文件为空或格式不支持，请检查文档入库状态")

        print("第 2 步：加载并预热本地 BGE 模型；首次加载需要一些时间。", flush=True)
        from backend.infra.embedding import EmbeddingService

        results = []
        with tempfile.TemporaryDirectory(prefix="supermew-retrieval-eval-") as temporary:
            # 本轮临时 BM25 文件路径；离开临时目录上下文后自动清理，不修改旧状态。
            temporary_state = Path(temporary) / "bm25_state.json"
            temporary_state.write_bytes(state_bytes)
            embeddings = EmbeddingService(state_path=temporary_state)
            warmup_started = perf_counter()
            embeddings.get_embeddings(["检索评测预热"])
            warmup_seconds = perf_counter() - warmup_started
            print(f"预热完成，耗时 {warmup_seconds:.2f} 秒。", flush=True)
            if args.compare_rerank:
                print(
                    f"第 3 步：执行 {len(dataset)} 道题，共享 Top{candidate_k} 候选，两组各取 Top{args.k}。",
                    flush=True,
                )
                print(f"重排模型：{settings.rerank_model}", flush=True)
            else:
                print(
                    f"第 3 步：执行 {len(dataset)} 道题，混合检索 Top{candidate_k} 候选，原序取 Top{args.k}。",
                    flush=True,
                )

            for item in dataset:
                started = perf_counter()
                docs = []
                candidates = []
                error = None
                try:
                    dense = embeddings.get_embeddings([item["question"]])[0]
                    sparse = embeddings.get_sparse_embedding(item["question"])
                    if not sparse:
                        raise ValueError("问题的稀疏向量为空")
                    candidates = manager.hybrid_retrieve(
                        dense_embedding=dense,
                        sparse_embedding=sparse,
                        top_k=candidate_k,
                        rrf_k=60,
                        filter_expr="chunk_level == 3",
                    )[:candidate_k]
                    if any(not doc.get("chunk_id") or not doc.get("text") for doc in candidates):
                        raise ValueError("检索结果缺少 chunk_id 或正文，请检查结果解析")
                    if len({doc["chunk_id"] for doc in candidates}) != len(candidates):
                        raise ValueError("候选池存在重复 chunk_id，请检查入库数据")
                    for doc in candidates:
                        source = snapshot_by_id.get(doc["chunk_id"])
                        if source is None or doc["text"] != source["text"]:
                            raise ValueError(f"检索结果正文与快照不一致：{doc['chunk_id']}")
                    docs = candidates[: args.k]
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    docs = []
                metrics = calculate_metrics(
                    [doc["chunk_id"] for doc in docs], item["relevant_chunk_ids"], args.k
                )
                result = {
                    "id": item["id"],
                    "question": item["question"],
                    "query_type": item.get("query_type", "unknown"),
                    "relevant_chunk_ids": item["relevant_chunk_ids"],
                    "retrieved_chunks": docs,
                    "metrics": metrics,
                    "elapsed_seconds": round(perf_counter() - started, 4),
                    "status": "error" if error else "ok",
                    "error": error,
                }
                if args.compare_rerank:
                    print("\nA组：混合检索原序", flush=True)
                    print_result(result, args.k, item.get("evidence_groups"))
                    rank_started = perf_counter()
                    rank_docs, rank_error, rank_meta = [], None, None
                    try:
                        if error:
                            raise RuntimeError("召回失败，未调用重排")
                        rank_docs, rank_meta = rerank_candidates(
                            item["question"], candidates, args.k, rerank_fn
                        )
                    except Exception as exc:
                        rank_error = f"{type(exc).__name__}: {exc}"
                        key = settings.rerank_api_key.get_secret_value()
                        if key:
                            rank_error = rank_error.replace(key, "[REDACTED]")
                    ranked_result = {
                        **result,
                        "retrieved_chunks": rank_docs,
                        "metrics": calculate_metrics(
                            [doc["chunk_id"] for doc in rank_docs],
                            item["relevant_chunk_ids"],
                            args.k,
                        ),
                        "elapsed_seconds": round(perf_counter() - rank_started, 4),
                        "status": "error" if rank_error else "ok",
                        "error": rank_error,
                        "rerank_meta": rank_meta,
                    }
                    result["reranked"] = ranked_result
                    print("\nB组：Reranker重排", flush=True)
                    print_result(ranked_result, args.k, item.get("evidence_groups"))
                result["candidate_chunks"] = [
                    {"chunk_id": doc["chunk_id"], "rrf_score": doc.get("score")}
                    for doc in candidates
                ]
                results.append(result)
                if not args.compare_rerank:
                    print_result(result, args.k, item.get("evidence_groups"))
    finally:
        client.close()

    summary = summarize(results)
    by_type = {
        query_type: summarize([row for row in results if row["query_type"] == query_type])
        for query_type in sorted({row["query_type"] for row in results})
    }
    created_at = datetime.now(timezone(timedelta(hours=8)))
    report = {
        "created_at": created_at.isoformat(),
        "config": {
            "dataset": str(dataset_path),
            "dataset_sha256": hashlib.sha256(dataset_path.read_bytes()).hexdigest(),
            "meta": str(meta_path) if meta_path is not None else None,
            "meta_sha256": (
                hashlib.sha256(meta_path.read_bytes()).hexdigest()
                if meta_path is not None
                else None
            ),
            "snapshot": str(snapshot_path),
            "snapshot_sha256": hashlib.sha256(snapshot_path.read_bytes()).hexdigest(),
            "collection": manager.collection_name,
            "corpus_verified": True,
            "corpus_verification": "chunk_id, text and metadata; excluding Milvus auto-generated primary id",
            "leaf_chunk_count": len(live),
            "embedding_model": settings.embedding_model,
            "embedding_device": settings.embedding_device,
            "retrieval": "dense + sparse (existing BM25) + RRF",
            "filter": "chunk_level == 3",
            "k": args.k,
            "rrf_k": 60,
            "candidate_k": candidate_k,
            "per_branch_candidate_limit": candidate_k * 2,
            "rerank": args.compare_rerank,
            "rerank_model": settings.rerank_model if args.compare_rerank else None,
            "mode": "paired_rerank_comparison" if args.compare_rerank else "baseline",
            "auto_merge": False,
            "query_rewrite": False,
            "bm25_state_sha256": hashlib.sha256(state_bytes).hexdigest(),
            "bm25_total_docs": state["total_docs"],
            "bm25_state_unchanged": state_path.read_bytes() == state_bytes,
            "warmup_seconds": round(warmup_seconds, 4),
            "recall_unit": "unique chunk_id",
            "aggregation": "macro average over all attempted questions; failed requests score zero",
        },
        "summary": summary,
        "by_query_type": by_type,
        "results": results,
    }
    if args.compare_rerank:
        ranked_results = [row["reranked"] for row in results]
        ranked_summary = summarize(ranked_results)
        report["comparison"] = {
            "baseline": summary,
            "reranked": ranked_summary,
            "delta": metric_delta(summary, ranked_summary),
            "by_query_type": {
                query_type: {
                    "baseline": by_type[query_type],
                    "reranked": summarize(
                        [row for row in ranked_results if row["query_type"] == query_type]
                    ),
                }
                for query_type in by_type
            },
        }
    prefix = "rerank_comparison" if args.compare_rerank else "retrieval"
    output = (
        resolve_path(args.output)
        if args.output
        else PROJECT_ROOT
        / "eval"
        / "results"
        / f"{prefix}_{created_at:%Y%m%d_%H%M%S_%f}_k{args.k}.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("\n第 4 步：汇总三个指标。")
    print_summary("A组：混合检索原序" if args.compare_rerank else "整体", summary, args.k)
    if args.compare_rerank:
        print_summary("B组：Reranker重排", ranked_summary, args.k)
        delta = report["comparison"]["delta"]
        print(
            f"\nB减A：Hit@{args.k} {delta['hit_at_k'] * 100:+.2f} 个百分点；"
            f"MRR@{args.k} {delta['mrr_at_k']:+.4f}；"
            f"Recall@{args.k} {delta['recall_at_k'] * 100:+.2f} 个百分点。",
            flush=True,
        )
    for query_type, group in by_type.items():
        print_summary(f"A组/{query_type}" if args.compare_rerank else query_type, group, args.k)
        if args.compare_rerank:
            print_summary(
                f"B组/{query_type}",
                report["comparison"]["by_query_type"][query_type]["reranked"],
                args.k,
            )
    print(f"\n逐题结果已保存：{output}", flush=True)
    failed = summary["failed_count"] + (
        ranked_summary["failed_count"] if args.compare_rerank else 0
    )
    return 1 if failed else 0


# 解析数据集、候选数和输出选项，启动手动检索评测。
def main():
    parser = argparse.ArgumentParser(
        description="混合检索及 Reranker 对照的 Hit@K、MRR@K、Recall@K 评测"
    )
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--dataset", default="eval/retrieval_dataset_50.json")
    parser.add_argument("--meta", help="指定题目元数据 JSON 路径，默认自动匹配同目录 .meta.json")
    parser.add_argument("--snapshot", default="eval/chunks_snapshot.json")
    parser.add_argument("--question-id", help="只评测指定题目，例如 q001")
    parser.add_argument("--output", help="指定 JSON 报告路径，默认按时间生成")
    parser.add_argument(
        "--compare-rerank", action="store_true", help="共享候选池，比较原序与重排后的 TopK"
    )
    parser.add_argument(
        "--candidate-k", type=int, default=20, help="两种模式统一的混合召回候选数量，默认 20"
    )
    args = parser.parse_args()
    if not 1 <= args.k <= 8192:
        parser.error("--k 必须在 1 到 8192 之间")
    if not args.k <= args.candidate_k <= 8192:
        parser.error("--candidate-k 必须不小于 --k，且不超过 8192")
    try:
        return run(args)
    except Exception as exc:
        print(f"评测未能完成：{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
