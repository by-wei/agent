"""定义身份认证与浏览器会话的 HTTP 路由，完成依赖注入并调用服务层。"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from backend.core.config import get_settings
from backend.core.exceptions import ApplicationError
from backend.core.security import get_current_user
from backend.modules.auth.models import User
from backend.modules.auth.schemas import (
    AuthResponse,
    CurrentUserResponse,
    LoginRequest,
    RegisterRequest,
)
from backend.modules.auth.service import (
    AuthService,
    auth_service,
    clear_refresh_cookie,
    set_refresh_cookie,
)

router = APIRouter(prefix="/auth", tags=["auth"])


# 提供可被测试替换的认证服务依赖。
def get_auth_service() -> AuthService:
    return auth_service


# 接收注册请求，创建账号并写入刷新凭据。
@router.post("/register", response_model=AuthResponse)
async def register(
    request: RegisterRequest,
    response: Response,
    service: AuthService = Depends(get_auth_service),
):
    payload, raw = await service.register(request)
    set_refresh_cookie(response, raw)
    return payload


# 验证登录请求，将访问令牌返回客户端并设置刷新凭据。
@router.post("/login", response_model=AuthResponse)
async def login(
    request: LoginRequest,
    response: Response,
    service: AuthService = Depends(get_auth_service),
):
    payload, raw = await service.login(request.username, request.password)
    set_refresh_cookie(response, raw)
    return payload


# 读取刷新凭据并轮换，失败时清除失效凭据。
@router.post("/refresh", response_model=AuthResponse)
async def refresh(
    request: Request,
    response: Response,
    service: AuthService = Depends(get_auth_service),
):
    try:
        payload, raw = await service.rotate(request.cookies.get(get_settings().auth_cookie_name))
    except ApplicationError as exc:
        denied = JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.message, "code": exc.code, "message": exc.message},
        )
        clear_refresh_cookie(denied)
        return denied
    except HTTPException as exc:
        denied = JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        clear_refresh_cookie(denied)
        return denied
    set_refresh_cookie(response, raw)
    return payload


# 撤销当前浏览器登录会话并清除刷新凭据。
@router.post("/logout", status_code=204)
async def logout(
    request: Request,
    service: AuthService = Depends(get_auth_service),
):
    await service.logout(request.cookies.get(get_settings().auth_cookie_name))
    response = Response(status_code=204)
    clear_refresh_cookie(response)
    return response


# 撤销当前用户全部会话并清除当前浏览器凭据。
@router.post("/logout-all", status_code=204)
async def logout_all(
    current_user: User = Depends(get_current_user),
    service: AuthService = Depends(get_auth_service),
):
    await service.logout_all(current_user.id)
    response = Response(status_code=204)
    clear_refresh_cookie(response)
    return response


# 返回已通过身份验证的当前用户资料。
@router.get("/me", response_model=CurrentUserResponse)
async def me(current_user: User = Depends(get_current_user)):
    return CurrentUserResponse(username=current_user.username, role=current_user.role)
