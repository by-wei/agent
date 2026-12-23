"""定义聊天会话与回答生成的业务异常及对应状态码。"""

from backend.core.exceptions import ApplicationError


class SessionNotFoundError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "会话不存在"):
        super().__init__(message, status_code=404, code="CHAT_SESSION_NOT_FOUND")


class ChatRunNotFoundError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "生成任务不存在"):
        super().__init__(message, status_code=404, code="CHAT_RUN_NOT_FOUND")


class ChatRunConflictError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str):
        super().__init__(message, status_code=409, code="CHAT_RUN_CONFLICT")


class ChatServiceUnavailableError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "服务正在重启，请稍后重试"):
        super().__init__(message, status_code=503, code="CHAT_SERVICE_UNAVAILABLE")


class ChatAuthInvalidError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "认证已失效"):
        super().__init__(message, status_code=401, code="CHAT_AUTH_INVALID")


class WebResearchDisabledError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "联网研究尚未启用，请配置搜索服务"):
        super().__init__(message, status_code=503, code="WEB_RESEARCH_DISABLED")
