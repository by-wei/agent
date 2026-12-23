"""导出 Milvus 中的叶子分块，供检索评测人工标注使用。

在项目根目录运行：
    uv run python eval/export_chunks.py
    uv run python eval/export_chunks.py --filename "故障排除.txt"
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from pymilvus import MilvusClient, MilvusException

from backend.core.config import get_settings

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_FIELDS = [
    "id",
    "chunk_id",
    "filename",
    "page_number",
    "chunk_level",
    "chunk_idx",
    "parent_chunk_id",
    "root_chunk_id",
    "text",
]


def export_chunks(client, collection_name, filename=None, batch_size=1000, timeout=10):
    """只读取三级叶子分块；使用迭代器遍历，避免 offset 分页窗口限制。"""
    if not client.has_collection(collection_name, timeout=timeout):
        raise ValueError(f"集合 {collection_name!r} 不存在，请先在项目页面上传文档。")

    filter_expr = "chunk_level == 3"
    if filename is not None:
        filter_expr += f" and filename == {json.dumps(filename, ensure_ascii=False)}"

    iterator = client.query_iterator(
        collection_name=collection_name,
        filter=filter_expr,
        output_fields=OUTPUT_FIELDS,
        batch_size=batch_size,
        timeout=timeout,
        consistency_level="Strong",
    )
    chunks = []
    try:
        while True:
            batch = iterator.next()
            if not batch:
                break
            chunks.extend({field: row.get(field) for field in OUTPUT_FIELDS} for row in batch)
    finally:
        iterator.close()

    chunks.sort(
        key=lambda row: (
            row.get("filename") or "",
            row.get("page_number") or 0,
            row.get("chunk_idx") or 0,
            row.get("id") or 0,
        )
    )
    return chunks


# 解析导出参数，读取分块并写入指定评测快照文件。
def main():
    parser = argparse.ArgumentParser(description="导出 Milvus 三级叶子分块为 JSON，不包含向量。")
    parser.add_argument("--filename", help="只导出指定文件，名称须与上传文件名完全一致")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("eval/chunks_snapshot.json"),
        help="输出路径；相对路径以项目根目录为基准",
    )
    parser.add_argument("--batch-size", type=int, default=1000, help="每批读取数量，默认 1000")
    parser.add_argument("--timeout", type=float, default=10, help="连接和查询超时秒数，默认 10")
    args = parser.parse_args()
    if not 1 <= args.batch_size <= 16384:
        parser.error("--batch-size 必须在 1 到 16384 之间")
    if args.timeout <= 0:
        parser.error("--timeout 必须大于 0")

    settings = get_settings()
    host, port = settings.milvus_host, settings.milvus_port
    collection_name = settings.milvus_collection
    output = args.output if args.output.is_absolute() else PROJECT_ROOT / args.output

    client = None
    try:
        client = MilvusClient(uri=f"http://{host}:{port}", timeout=args.timeout)
        chunks = export_chunks(
            client, collection_name, args.filename, args.batch_size, args.timeout
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(chunks, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (MilvusException, OSError, ValueError) as exc:
        print(f"导出失败：{exc}", file=sys.stderr)
        print("请确认 Milvus 已启动，且项目 .env 中的连接配置正确。", file=sys.stderr)
        return 1
    finally:
        if client is not None:
            client.close()

    counts = Counter(row.get("filename") or "未知文件" for row in chunks)
    print(f"集合：{collection_name}")
    print(f"已导出 {len(chunks)} 个三级叶子分块，来自 {len(counts)} 个文件。")
    print(f"输出：{output.resolve()}")
    for filename, count in sorted(counts.items()):
        print(f"  {filename}: {count} 个分块")
    if not chunks:
        print("未找到匹配分块，请先上传文档，或检查 --filename 是否与上传文件名一致。")

    chunk_ids = [row.get("chunk_id") for row in chunks]
    duplicate_count = sum(
        count - 1 for chunk_id, count in Counter(chunk_ids).items() if chunk_id and count > 1
    )
    if duplicate_count:
        print(
            f"注意：存在 {duplicate_count} 条重复 chunk_id 记录，已全部保留，请在评测前检查入库数据。"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
