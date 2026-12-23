"""定义业务异常基类，将业务错误和未知异常转换为统一响应。"""

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from backend.core.logging import get_logger

logger = get_logger(__name__)


class ApplicationError(Exception):
    # 保存业务提示、状态码、业务错误码和可选响应头。
    def __init__(
        self,
        message: str,
        status_code: int = 400,
        code: str = "APPLICATION_ERROR",
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.headers = headers


# 将异常映射为可对外返回的状态码和提示，隐藏内部服务细节。
def public_error(exc: Exception) -> tuple[int, str]:
    status = getattr(exc, "status_code", None)
    if status == 429:
        return 429, "上游模型服务触发限流或额度限制，请稍后重试或检查账号额度"
    if status in (401, 403):
        return 502, "上游模型服务认证失败，请检查服务器模型配置"
    cause = exc
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, httpx.TimeoutException):
            return 504, "模型服务响应超时，请稍后重试或检查网络连接"
        if isinstance(cause, httpx.ConnectError):
            return 503, "无法连接模型服务，请检查网络、代理和服务器模型地址配置"
        cause = cause.__cause__ or cause.__context__
    return 500, "服务暂时不可用，请稍后重试"


# 为应用注册业务异常与未知异常的统一处理器。
def install_exception_handlers(app: FastAPI) -> None:
    # 输出兼容前端的业务错误字段和状态码。
    @app.exception_handler(ApplicationError)
    async def application_error(request: Request, exc: ApplicationError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.message, "code": exc.code, "message": exc.message},
            headers=exc.headers,
        )

    # 记录未知异常，并向客户端返回经过处理的稳定错误信息。
    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception):
        request_id = getattr(request.state, "request_id", "")
        logger.error(
            "Unhandled request error: %s request_id=%s",
            request.url.path,
            request_id,
            exc_info=exc,
        )
        code, message = public_error(exc)
        return JSONResponse(
            status_code=code,
            content={"detail": message, "code": "INTERNAL_ERROR", "message": message},
            headers={"X-Request-ID": request_id},
        )
