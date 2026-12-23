"""定义身份认证与浏览器会话的业务异常及对应状态码。"""

from backend.core.exceptions import ApplicationError


class InvalidAuthInputError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "用户名或密码无效"):
        super().__init__(message, status_code=400, code="AUTH_INVALID_INPUT")


class InvalidCredentialsError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "用户名或密码错误"):
        super().__init__(message, status_code=401, code="AUTH_INVALID_CREDENTIALS")


class RefreshTokenInvalidError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "登录凭据已过期或失效，请重新登录"):
        super().__init__(message, status_code=401, code="AUTH_REFRESH_INVALID")


class UsernameConflictError(ApplicationError):
    # 初始化本类业务异常的提示、状态码和稳定错误码。
    def __init__(self, message: str = "用户名已存在"):
        super().__init__(message, status_code=409, code="AUTH_USERNAME_CONFLICT")
