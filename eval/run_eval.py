"""
SuperMew 检索评测脚本
评测维度：
1. 检索质量 (Recall, Precision, MRR, Hit Rate)
2. 查询重写效果对比
3. Rerank效果对比
4. 端到端关键词覆盖率
"""

import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Dict, List

from backend.core.config import PROJECT_ROOT
from backend.infra.embedding import embedding_service
from backend.infra.milvus import MilvusManager
from backend.rag.pipeline import run_rag_graph
from backend.rag.retriever import (
    generate_hypothetical_document,
    retrieve_documents,
    step_back_expand,
)


class RetrievalEvaluator:
    """检索评测器"""

    # 保存评测数据路径或结果对象，并初始化当前评测状态。
    def __init__(self, dataset_path: str = "eval/test_dataset.json"):
        path = Path(dataset_path)
        self.dataset_path = path if path.is_absolute() else PROJECT_ROOT / path
        self.dataset = self._load_dataset()
        self.results = []

    def _load_dataset(self) -> List[Dict]:
        """加载评测数据集"""
        with open(self.dataset_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def evaluate_single(self, item: Dict) -> Dict:
        """评测单条数据"""
        question = item["question"]
        expected_keywords = item.get("expected_keywords", [])

        print(f"\n{'=' * 60}")
        print(f"[{item['id']}] 问题: {question}")
        print(f"{'=' * 60}")

        # 1. 原始检索
        print("\n[1/4] 原始检索...")
        raw_result = retrieve_documents(question, top_k=5)
        raw_docs = raw_result.get("docs", [])
        raw_meta = raw_result.get("meta", {})

        # 2. 查询重写检索
        print("[2/4] 查询重写检索...")
        rewrite_result = run_rag_graph(question)
        rewrite_docs = rewrite_result.get("docs", [])
        rewrite_meta = rewrite_result.get("rag_trace", {})

        # 3. 统计指标
        print("[3/4] 计算指标...")
        metrics = self._calculate_metrics(
            question=question,
            raw_docs=raw_docs,
            rewrite_docs=rewrite_docs,
            expected_keywords=expected_keywords,
        )

        # 4. 输出结果
        print("[4/4] 生成报告...")
        result = {
            "id": item["id"],
            "question": question,
            "difficulty": item.get("difficulty", "unknown"),
            "raw_docs_count": len(raw_docs),
            "rewrite_docs_count": len(rewrite_docs),
            "retrieval_mode": raw_meta.get("retrieval_mode", "unknown"),
            "rerank_applied": raw_meta.get("rerank_applied", False),
            "auto_merge_applied": raw_meta.get("auto_merge_applied", False),
            "rewrite_strategy": rewrite_meta.get("expansion_type", "none"),
            "metrics": metrics,
        }

        self.results.append(result)
        self._print_result(result)

        return result

    def _calculate_metrics(
        self,
        question: str,
        raw_docs: List[Dict],
        rewrite_docs: List[Dict],
        expected_keywords: List[str],
    ) -> Dict:
        """计算评测指标"""
        metrics = {}

        # 1. 文档数量
        metrics["raw_doc_count"] = len(raw_docs)
        metrics["rewrite_doc_count"] = len(rewrite_docs)

        # 2. 关键词覆盖率 (端到端)
        all_retrieved_text = " ".join([doc.get("text", "") for doc in raw_docs])
        keyword_hits = sum(1 for kw in expected_keywords if kw in all_retrieved_text)
        metrics["keyword_coverage"] = (
            keyword_hits / len(expected_keywords) if expected_keywords else 0
        )

        # 3. 查询重写后关键词覆盖率
        rewrite_text = " ".join([doc.get("text", "") for doc in rewrite_docs])
        rewrite_keyword_hits = sum(1 for kw in expected_keywords if kw in rewrite_text)
        metrics["rewrite_keyword_coverage"] = (
            rewrite_keyword_hits / len(expected_keywords) if expected_keywords else 0
        )

        # 4. Rerank 分数统计
        rerank_scores = [
            doc.get("rerank_score") for doc in raw_docs if doc.get("rerank_score") is not None
        ]
        if rerank_scores:
            metrics["rerank_score_max"] = max(rerank_scores)
            metrics["rerank_score_avg"] = sum(rerank_scores) / len(rerank_scores)
        else:
            metrics["rerank_score_max"] = None
            metrics["rerank_score_avg"] = None

        # 5. RRF 排名分布
        rrf_ranks = [doc.get("rrf_rank") for doc in raw_docs if doc.get("rrf_rank") is not None]
        metrics["rrf_rank_min"] = min(rrf_ranks) if rrf_ranks else None

        # 6. Auto-merge 效果
        merged_count = sum(1 for doc in raw_docs if doc.get("merged_from_children"))
        metrics["merged_chunk_count"] = merged_count

        return metrics

    def _print_result(self, result: Dict):
        """打印单条结果"""
        m = result["metrics"]

        print("\n📊 评测结果:")
        print(f"  难度: {result['difficulty']}")
        print(f"  检索模式: {result['retrieval_mode']}")
        print(f"  Rerank: {'✓' if result['rerank_applied'] else '✗'}")
        print(f"  Auto-merge: {'✓' if result['auto_merge_applied'] else '✗'}")
        print(f"  重写策略: {result['rewrite_strategy']}")
        print("\n📈 指标:")
        print(f"  原始检索文档数: {result['raw_docs_count']}")
        print(f"  重写后文档数: {result['rewrite_docs_count']}")
        print(f"  关键词覆盖率: {m['keyword_coverage']:.1%}")
        print(f"  重写后覆盖率: {m['rewrite_keyword_coverage']:.1%}")
        if m["rerank_score_max"] is not None:
            print(f"  Rerank最高分: {m['rerank_score_max']:.4f}")
            print(f"  Rerank平均分: {m['rerank_score_avg']:.4f}")
        print(f"  合并片段数: {m['merged_chunk_count']}")

    def run_all(self):
        """运行全部评测"""
        print(f"\n🚀 开始评测，共 {len(self.dataset)} 条测试数据")
        print(f"📁 数据集: {self.dataset_path}")
        print(f"⏰ 时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

        for item in self.dataset:
            try:
                self.evaluate_single(item)
            except Exception as e:
                print(f"\n❌ 评测失败 [{item['id']}]: {e}")
                import traceback

                traceback.print_exc()

        self.print_summary()
        self.save_results()

    def print_summary(self):
        """打印汇总统计"""
        if not self.results:
            print("\n⚠️ 没有评测结果")
            return

        print(f"\n{'=' * 60}")
        print(f"📊 汇总统计 ({len(self.results)} 条)")
        print(f"{'=' * 60}")

        # 按难度分组
        by_difficulty = defaultdict(list)
        for r in self.results:
            by_difficulty[r["difficulty"]].append(r)

        for diff, items in by_difficulty.items():
            print(f"\n【{diff.upper()}】{len(items)} 条")

            avg_keyword_cov = sum(r["metrics"]["keyword_coverage"] for r in items) / len(items)
            avg_rewrite_cov = sum(r["metrics"]["rewrite_keyword_coverage"] for r in items) / len(
                items
            )

            print(f"  平均关键词覆盖率: {avg_keyword_cov:.1%}")
            print(f"  重写后平均覆盖率: {avg_rewrite_cov:.1%}")
            print(f"  覆盖率提升: {(avg_rewrite_cov - avg_keyword_cov):.1%}")

        # 整体统计
        print("\n【整体】")
        all_keyword_cov = sum(r["metrics"]["keyword_coverage"] for r in self.results) / len(
            self.results
        )
        all_rewrite_cov = sum(r["metrics"]["rewrite_keyword_coverage"] for r in self.results) / len(
            self.results
        )
        rerank_applied_count = sum(1 for r in self.results if r["rerank_applied"])

        print(f"  平均关键词覆盖率: {all_keyword_cov:.1%}")
        print(f"  重写后平均覆盖率: {all_rewrite_cov:.1%}")
        print(f"  Rerank应用率: {rerank_applied_count}/{len(self.results)}")

    def save_results(self):
        """保存评测结果"""
        output_dir = PROJECT_ROOT / "eval/results"
        output_dir.mkdir(exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_path = output_dir / f"eval_{timestamp}.json"

        report = {
            "timestamp": datetime.now().isoformat(),
            "dataset": str(self.dataset_path),
            "total_count": len(self.results),
            "results": self.results,
        }

        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)

        print(f"\n💾 结果已保存: {output_path}")


class StrategyComparator:
    """策略对比评测器"""

    # 保存评测数据路径或结果对象，并初始化当前评测状态。
    def __init__(self):
        self.milvus = MilvusManager()

    def compare_retrieval_modes(self, question: str, top_k: int = 5):
        """对比不同检索模式"""
        print(f"\n{'=' * 60}")
        print("🔍 检索模式对比")
        print(f"问题: {question}")
        print(f"{'=' * 60}")

        # 1. 仅密集检索
        print("\n[1] 密集检索 (BGE-M3)...")
        dense_emb = embedding_service.get_embeddings([question])[0]
        dense_results = self.milvus.dense_retrieve(dense_emb, top_k=top_k)

        # 2. 仅稀疏检索 (BM25)
        print("[2] 稀疏检索 (BM25)...")
        sparse_emb = embedding_service.get_sparse_embedding(question)
        sparse_results = self.milvus.sparse_retrieve(sparse_emb, top_k=top_k)

        # 3. 混合检索
        print("[3] 混合检索 (Dense + Sparse)...")
        hybrid_result = retrieve_documents(question, top_k=top_k)
        hybrid_results = hybrid_result.get("docs", [])

        # 对比结果
        print("\n📊 结果对比:")
        print(f"  密集检索: {len(dense_results)} 个结果")
        print(f"  稀疏检索: {len(sparse_results)} 个结果")
        print(f"  混合检索: {len(hybrid_results)} 个结果")

        # 显示前3个结果
        for mode, results in [
            ("密集", dense_results),
            ("稀疏", sparse_results),
            ("混合", hybrid_results),
        ]:
            print(f"\n【{mode}检索 Top-3】")
            for i, doc in enumerate(results[:3], 1):
                text_preview = doc.get("text", "")[:50].replace("\n", " ")
                score = doc.get("score", "N/A")
                print(
                    f"  {i}. [{score:.4f if isinstance(score, float) else score}] {text_preview}..."
                )

        return {"dense": dense_results, "sparse": sparse_results, "hybrid": hybrid_results}

    def compare_query_rewrite(self, question: str):
        """对比查询重写策略"""
        print(f"\n{'=' * 60}")
        print("✏️ 查询重写对比")
        print(f"问题: {question}")
        print(f"{'=' * 60}")

        # 原始查询
        print("\n[1] 原始查询检索...")
        raw_result = retrieve_documents(question, top_k=5)

        # 使用退步问题进行查询扩展。
        print("[2] Step-back 重写...")
        stepback = step_back_expand(question)
        stepback_query = stepback.get("expanded_query", question)
        stepback_result = retrieve_documents(stepback_query, top_k=5)

        # 使用假设性文档进行查询扩展。
        print("[3] HyDE 重写...")
        hyde_doc = generate_hypothetical_document(question)
        hyde_result = retrieve_documents(hyde_doc, top_k=5)

        print("\n📊 重写结果:")
        print(f"  原始查询: {question}")
        print(f"  Step-back退步问题: {stepback.get('step_back_question', 'N/A')}")
        print(f"  HyDE假设文档: {hyde_doc[:80]}...")

        return {"raw": raw_result, "stepback": stepback_result, "hyde": hyde_result}


def main():
    """主函数"""
    import argparse

    parser = argparse.ArgumentParser(description="SuperMew 检索评测")
    parser.add_argument(
        "--mode", choices=["full", "compare", "single"], default="full", help="评测模式"
    )
    parser.add_argument("--question", type=str, help="单条评测问题")
    parser.add_argument(
        "--dataset", type=str, default="eval/test_dataset.json", help="评测数据集路径"
    )

    args = parser.parse_args()

    if args.mode == "full":
        evaluator = RetrievalEvaluator(args.dataset)
        evaluator.run_all()

    elif args.mode == "compare":
        comparator = StrategyComparator()
        question = args.question or "什么是RAG检索增强生成？"
        comparator.compare_retrieval_modes(question)
        comparator.compare_query_rewrite(question)

    elif args.mode == "single":
        if not args.question:
            print("❌ 单条评测模式需要 --question 参数")
            return
        evaluator = RetrievalEvaluator(args.dataset)
        item = {"id": 0, "question": args.question, "expected_keywords": [], "difficulty": "custom"}
        evaluator.evaluate_single(item)


if __name__ == "__main__":
    main()
