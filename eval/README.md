# 检索评测指南

## 1. 评测数据集格式

在 `eval/test_dataset.json` 中维护你的评测数据：

```json
[
  {
    "id": 1,
    "question": "什么是RAG？",
    "expected_keywords": ["检索增强生成", "Retrieval-Augmented Generation"],
    "expected_doc_ids": ["doc_xxx_001", "doc_xxx_002"],
    "difficulty": "easy"
  }
]
```

字段说明：
- `question`: 测试问题
- `expected_keywords`: 答案中应包含的关键词（用于自动评估）
- `expected_doc_ids`: 期望命中的文档chunk_id（用于检索评估）
- `difficulty`: easy/medium/hard

## 2. 评测指标

### 检索质量指标
- **Recall@K**: 在前K个结果中，命中了多少期望文档
- **Precision@K**: 前K个结果中，有多少是相关的
- **MRR (Mean Reciprocal Rank)**: 第一个相关文档的排名倒数
- **Hit Rate**: 是否至少命中一个期望文档

### 端到端指标
- **Keyword Coverage**: 最终回答覆盖了多少期望关键词
- **Answer Relevance**: LLM评估回答与问题的相关性（1-5分）

## 3. 运行评测

```bash
uv run --no-sync python -m eval.run_eval
```

## 4. 评测维度

1. **基线对比**: 密集 vs 稀疏 vs 混合
2. **查询重写**: 原始查询 vs step_back vs HyDE
3. **Rerank效果**: 有Rerank vs 无Rerank
4. **Auto-merge效果**: 有合并 vs 无合并


## 5. 统一配置与离线回归

所有评测入口使用 `backend.core.config`，与后端共用同一份 `.env` 和路径解析规则。指标测试不会初始化模型或连接 Milvus：

```powershell
uv run --no-sync pytest
```

真实检索评测需先启动 Milvus、上传文档并准备本地模型。导出快照后核对人工标签，再比较同一候选池上的重排效果：

```powershell
uv run --no-sync python -m eval.export_chunks
uv run --no-sync python -m eval.run_retrieval_eval --question-id q001
uv run --no-sync python -m eval.run_retrieval_eval --compare-rerank --candidate-k 15 --k 5
```

`eval/results/` 保存运行结果，默认不纳入 Git。
