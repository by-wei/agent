"""定义知识库与成员授权的业务异常及对应状态码。"""

from backend.core.exceptions import ApplicationError


class KnowledgeBaseNotFoundError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "知识库不存在"):
        super().__init__(message, status_code=404, code="KNOWLEDGE_BASE_NOT_FOUND")


class KnowledgePermissionDeniedError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "知识库权限不足"):
        super().__init__(message, status_code=403, code="KNOWLEDGE_PERMISSION_DENIED")


class KnowledgeValidationError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str):
        super().__init__(message, status_code=400, code="KNOWLEDGE_VALIDATION_ERROR")


class KnowledgeUserNotFoundError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "用户不存在"):
        super().__init__(message, status_code=404, code="KNOWLEDGE_USER_NOT_FOUND")
