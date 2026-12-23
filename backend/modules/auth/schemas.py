"""定义身份认证与浏览器会话接口的请求校验与响应数据结构。"""

from pydantic import BaseModel


class RegisterRequest(BaseModel):
    username: str
    password: str
    role: str | None = "user"
    admin_code: str | None = None


class LoginRequest(BaseModel):
    username: str
    password: str


class AuthResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    username: str
    role: str


class CurrentUserResponse(BaseModel):
    username: str
    role: str
