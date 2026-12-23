"""声明检索增强包，并在应用关闭时释放已创建的向量存储连接。"""

import sys


def close_rag() -> None:
    """关闭已初始化的向量存储，清理时避免额外加载未使用的向量依赖。"""
    legacy = sys.modules.get("backend.infra.milvus")
    if legacy is not None and legacy.get_milvus_store.cache_info().currsize:
        legacy.get_milvus_store().close()
    versioned = sys.modules.get("backend.infra.version_vectors")
    if versioned is not None and versioned.get_version_store.cache_info().currsize:
        versioned.get_version_store().close()
