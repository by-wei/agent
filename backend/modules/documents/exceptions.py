"""定义文档版本与索引任务的业务异常及对应状态码。"""

from backend.core.exceptions import ApplicationError


class OwnershipLost(RuntimeError):
    """工作进程失去有效租约或候选发布资格时抛出的异常。"""


class DocumentNotFoundError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "文档不存在"):
        super().__init__(message, status_code=404, code="DOCUMENT_NOT_FOUND")


class IndexJobNotFoundError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "任务不存在"):
        super().__init__(message, status_code=404, code="INDEX_JOB_NOT_FOUND")


class InvalidFilenameError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "文件名无效"):
        super().__init__(message, status_code=400, code="DOCUMENT_INVALID_FILENAME")


class FileTooLargeError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "上传文件超出大小限制"):
        super().__init__(message, status_code=413, code="DOCUMENT_FILE_TOO_LARGE")


class EmptyFileError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "上传文件不能为空"):
        super().__init__(message, status_code=400, code="DOCUMENT_EMPTY_FILE")


class DocumentIndexFailedError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str):
        super().__init__(message, status_code=422, code="DOCUMENT_INDEX_FAILED")


class TooManyKnowledgeBasesError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "一次最多选择 20 个知识库"):
        super().__init__(message, status_code=400, code="DOCUMENT_TOO_MANY_KBS")


class RetrievalAuthInvalidError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "认证已失效"):
        super().__init__(message, status_code=401, code="RETRIEVAL_AUTH_INVALID")
