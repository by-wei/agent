"""验证指标的排名截断、重复分块、部分召回以及失败题分母。"""

import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import Mock

from eval.run_retrieval_eval import (
    PROJECT_ROOT,
    calculate_metrics,
    corpus_digest,
    format_chunk_preview,
    load_inputs,
    rerank_candidates,
    summarize,
    validate_evidence_groups,
)


class RetrievalMetricsTests(unittest.TestCase):
    # 验证部分召回与首个正确结果排名按约定计算。
    def test_partial_recall_and_first_correct_rank(self):
        score = calculate_metrics(["noise", "a", "noise2"], ["a", "b"], 5)
        self.assertEqual(score["hit_at_k"], 1.0)
        self.assertEqual(score["first_relevant_rank"], 2)
        self.assertEqual(score["reciprocal_rank_at_k"], 0.5)
        self.assertEqual(score["recall_at_k"], 0.5)
        self.assertEqual(score["missing_chunk_ids"], ["b"])

    # 验证截断范围之外的相关结果不计入指标。
    def test_relevant_result_outside_k_does_not_count(self):
        score = calculate_metrics(["noise", "noise2", "a"], ["a"], 2)
        self.assertEqual(score["hit_at_k"], 0.0)
        self.assertEqual(score["reciprocal_rank_at_k"], 0.0)
        self.assertEqual(score["recall_at_k"], 0.0)
        self.assertIsNone(score["first_relevant_rank"])

    # 验证重复结果不会提高召回率或改变原始排名。
    def test_duplicate_result_does_not_inflate_recall_or_change_rank(self):
        score = calculate_metrics(["noise", "noise", "a", "a"], ["a", "b"], 4)
        self.assertEqual(score["first_relevant_rank"], 3)
        self.assertAlmostEqual(score["reciprocal_rank_at_k"], 1 / 3)
        self.assertEqual(score["recall_at_k"], 0.5)

    # 验证不同金标分块分别计数，即使其文本重叠。
    def test_overlapping_gold_chunks_are_counted_separately(self):
        score = calculate_metrics(["a"], ["a", "b", "c"], 5)
        self.assertEqual(score["hit_at_k"], 1.0)
        self.assertAlmostEqual(score["recall_at_k"], 1 / 3)

    # 验证缺少金标的样本不会被静默评分。
    def test_empty_gold_is_not_silently_scored(self):
        with self.assertRaises(ValueError):
            calculate_metrics(["a"], [], 5)

    # 验证失败查询以零分保留在宏平均分母中。
    def test_failed_query_remains_in_macro_average(self):
        rows = [
            {"status": "ok", "metrics": calculate_metrics(["a"], ["a", "b"], 5)},
            {"status": "error", "metrics": calculate_metrics([], ["c"], 5)},
        ]
        summary = summarize(rows)
        self.assertEqual(summary["question_count"], 2)
        self.assertEqual(summary["failed_count"], 1)
        self.assertEqual(summary["hit_at_k"], 0.5)
        self.assertEqual(summary["mrr_at_k"], 0.5)
        self.assertEqual(summary["recall_at_k"], 0.25)

    # 验证快照核验忽略内部编号变化并识别证据内容变化。
    def test_snapshot_check_ignores_internal_id_but_detects_changed_evidence(self):
        snapshot = [{"id": 10, "chunk_id": "a", "text": "original evidence"}]
        reinserted = [{"id": 99, "chunk_id": "a", "text": "original evidence"}]
        changed = [{"id": 99, "chunk_id": "a", "text": "changed evidence"}]
        self.assertEqual(corpus_digest(snapshot), corpus_digest(reinserted))
        self.assertNotEqual(corpus_digest(snapshot), corpus_digest(changed))

    # 验证命中预览可展示位于无关开头之后的证据。
    def test_matched_preview_shows_evidence_after_unrelated_chunk_start(self):
        quote = "尘盒安装后仍报警未安装；检查安装位置和感应传感器。"
        text = "电池故障，与当前问题无关。" * 10 + "\n\n" + quote
        preview = format_chunk_preview(
            {"chunk_id": "chunk13", "text": text},
            True,
            [{"chunk_ids": ["chunk13"], "quote": quote}],
        )
        self.assertEqual(preview, "命中依据：" + quote)

    # 验证最简标注仍展示完整命中文本。
    def test_minimal_labels_show_full_matched_text(self):
        text = "unrelated start " * 10 + "evidence at the end"
        preview = format_chunk_preview({"chunk_id": "a", "text": text}, True)
        self.assertIn("evidence at the end", preview)

    # 验证不属于对应分块的原文证据标注被拒绝。
    def test_wrong_evidence_quote_is_rejected(self):
        item = {
            "id": "q002",
            "relevant_chunk_ids": ["chunk13"],
            "evidence_groups": [{"chunk_ids": ["chunk13"], "quote": "dust box evidence"}],
        }
        with self.assertRaisesRegex(ValueError, "证据原文不在标注分块"):
            validate_evidence_groups(item, {"chunk13": {"text": "only battery evidence"}})

    # 验证重排可提升共享池中原先位于展示范围外的候选。
    def test_rerank_can_promote_a_shared_candidate_outside_original_top_k(self):
        candidates = [{"chunk_id": str(i), "text": f"document {i}"} for i in range(6)]
        ranked = [{**candidates[5], "rerank_score": 0.9}, {**candidates[0], "rerank_score": 0.1}]
        rerank_fn = Mock(return_value=(ranked, {"rerank_enabled": True, "rerank_applied": True}))
        result, _ = rerank_candidates("question", candidates, 2, rerank_fn)
        rerank_fn.assert_called_once_with(query="question", docs=candidates, top_k=2)
        self.assertEqual([doc["chunk_id"] for doc in candidates], [str(i) for i in range(6)])
        before = calculate_metrics([doc["chunk_id"] for doc in candidates[:2]], ["5"], 2)
        after = calculate_metrics([doc["chunk_id"] for doc in result], ["5"], 2)
        self.assertEqual(before["hit_at_k"], 0)
        self.assertEqual(after["hit_at_k"], 1)
        self.assertEqual(after["reciprocal_rank_at_k"], 1)
        self.assertEqual(after["recall_at_k"], 1)

    # 验证接口失败后的原序回退不算作成功重排。
    def test_failed_api_fallback_is_not_accepted_as_successful_reranking(self):
        docs = [{"chunk_id": "a", "text": "document"}]
        rerank_fn = Mock(
            return_value=(
                docs,
                {
                    "rerank_enabled": True,
                    "rerank_applied": True,
                    "rerank_error": "HTTP 401",
                },
            )
        )
        with self.assertRaisesRegex(RuntimeError, "HTTP 401"):
            rerank_candidates("question", docs, 1, rerank_fn)

    # 验证重排返回重复候选时被拒绝。
    def test_duplicate_rerank_results_are_rejected(self):
        docs = [{"chunk_id": "a", "text": "A"}, {"chunk_id": "b", "text": "B"}]
        duplicate = {**docs[0], "rerank_score": 0.9}
        rerank_fn = Mock(
            return_value=(
                [duplicate, duplicate],
                {
                    "rerank_enabled": True,
                    "rerank_applied": True,
                },
            )
        )
        with self.assertRaisesRegex(RuntimeError, "重复分块"):
            rerank_candidates("question", docs, 2, rerank_fn)

    # 验证重排不能返回共享候选池之外的内容。
    def test_rerank_output_outside_shared_pool_is_rejected(self):
        docs = [{"chunk_id": "a", "text": "A"}]
        rerank_fn = Mock(
            return_value=(
                [{"chunk_id": "other", "text": "B", "rerank_score": 1}],
                {
                    "rerank_enabled": True,
                    "rerank_applied": True,
                },
            )
        )
        with self.assertRaisesRegex(RuntimeError, "候选池以外"):
            rerank_candidates("question", docs, 1, rerank_fn)

    # 验证 50 题评测集自动合并配套 .meta.json 中的题型与证据组标注。
    def test_load_inputs_merges_sidecar_meta_annotations(self):
        dataset, _ = load_inputs(
            PROJECT_ROOT / "eval/retrieval_dataset_50.json",
            PROJECT_ROOT / "eval/chunks_snapshot.json",
        )
        self.assertEqual(len(dataset), 50)
        self.assertEqual(
            Counter(item.get("query_type") for item in dataset),
            {
                "direct_lookup": 10,
                "paraphrase": 20,
                "condition_disambiguation": 10,
                "multi_evidence": 10,
            },
        )
        self.assertTrue(all(item.get("evidence_groups") for item in dataset))

    # 验证元数据文件无 annotations 字段时，保留主文件原有标注。
    def test_load_inputs_keeps_inline_annotations_without_meta_annotations(self):
        dataset, _ = load_inputs(
            PROJECT_ROOT / "eval/retrieval_dataset.json",
            PROJECT_ROOT / "eval/chunks_snapshot.json",
        )
        self.assertEqual(len(dataset), 10)
        self.assertEqual(
            Counter(item.get("query_type") for item in dataset),
            {"direct_lookup": 4, "paraphrase": 4, "multi_evidence": 2},
        )

    # 验证元数据文件哈希与数据集不匹配时直接拒绝加载。
    def test_load_inputs_rejects_mismatched_meta_hash(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset_path = root / "sample.json"
            meta_path = root / "sample.meta.json"
            snapshot_path = root / "snapshot.json"
            dataset_path.write_text(
                json.dumps(
                    [{"id": "r001", "question": "测试问题", "relevant_chunk_ids": ["c1"]}],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            snapshot_path.write_text(
                json.dumps([{"chunk_id": "c1", "chunk_level": 3, "text": "证据正文"}]),
                encoding="utf-8",
            )
            meta_path.write_text(
                json.dumps(
                    {
                        "dataset_sha256": "0" * 64,
                        "annotations": [{"id": "r001", "query_type": "direct_lookup"}],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "哈希不一致"):
                load_inputs(dataset_path, snapshot_path)


if __name__ == "__main__":
    unittest.main()
