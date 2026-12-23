"""登记业务模块模型，供统一元数据初始化和迁移检查使用。"""


def load_all_models() -> None:
    """导入全部业务 ORM 模型，使共享元数据包含完整表结构。"""
    import backend.modules.auth.models  # noqa: F401
    import backend.modules.chat.models  # noqa: F401
    import backend.modules.documents.models  # noqa: F401
    import backend.modules.knowledge.models  # noqa: F401
    import backend.rag.models  # noqa: F401
