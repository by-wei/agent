"""实现身份认证与浏览器会话的业务规则，协调仓储与下层能力。"""

import asyncio
import hashlib
import secrets
from datetime import timedelta
from uuid import uuid4

from fastapi import Response
from sqlalchemy.exc import IntegrityError

from backend.common.time import utc_now
from backend.core.config import get_settings
from backend.core.security import (
    create_access_token,
    get_password_hash,
    resolve_role,
    verify_password,
)
from backend.infra.database import AsyncSessionLocal
from backend.modules.auth.exceptions import (
    InvalidAuthInputError,
    InvalidCredentialsError,
    RefreshTokenInvalidError,
    UsernameConflictError,
)
from backend.modules.auth.repository import AuthRepository


# 将刷新令牌转换为固定长度摘要，避免在数据库中保存明文。
def digest(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


class AuthService:
    # 注入数据库会话工厂与认证仓储，便于离线测试替换。
    def __init__(self, factory=AsyncSessionLocal, repository: AuthRepository | None = None):
        self.factory = factory
        self.repository = repository or AuthRepository()

    # 生成刷新凭据与访问令牌，将摘要登记到指定或新建的令牌族。
    async def _grant(self, db, user, family_id: str | None = None):
        settings = get_settings()
        raw = secrets.token_urlsafe(48)
        family = family_id or uuid4().hex
        self.repository.add_refresh_token(
            db,
            token_hash=digest(raw),
            user_id=user.id,
            family_id=family,
            expires_at=utc_now() + timedelta(days=settings.auth_refresh_days),
        )
        token = create_access_token(
            user.username, user.role, auth_version=user.auth_version, family_id=family
        )
        return {
            "access_token": token,
            "token_type": "bearer",
            "username": user.username,
            "role": user.role,
        }, raw

    # 校验注册输入与角色，计算密码摘要后创建用户并签发登录凭据。
    async def register(self, request):
        username = request.username.strip()
        password = request.password.strip()
        if not username or not password or len(username) > 100 or len(password) > 1024:
            raise InvalidAuthInputError()
        role = resolve_role(request.role, request.admin_code)
        password_hash = await asyncio.to_thread(get_password_hash, password)
        try:
            async with self.factory() as db, db.begin():
                user = await self.repository.create_user(
                    db, username=username, password_hash=password_hash, role=role
                )
                return await self._grant(db, user)
        except IntegrityError:
            raise UsernameConflictError() from None

    # 验证账号密码，在事务中读取当前用户并签发新的浏览器会话。
    async def login(self, username: str, password: str):
        async with self.factory() as db, db.begin():
            user = await self.repository.get_user_by_username_for_update(db, username)
            if user is None or not await asyncio.to_thread(
                verify_password, password, user.password_hash
            ):
                raise InvalidCredentialsError()
            if not user.password_hash.startswith("pbkdf2_sha256$"):
                user.password_hash = await asyncio.to_thread(get_password_hash, password)
            return await self._grant(db, user)

    # 原子轮换刷新令牌；发现旧令牌重放时撤销整个令牌族。
    async def rotate(self, raw: str | None):
        rejected = False
        grant = None
        async with self.factory() as db, db.begin():
            token_hash = digest(raw) if raw else None
            locator = (
                await self.repository.get_refresh_token(db, token_hash) if token_hash else None
            )
            if locator is None:
                rejected = True
            else:
                user = await self.repository.get_user_by_id_for_update(db, locator.user_id)
                row = await self.repository.get_refresh_token_for_update(db, token_hash)
                now = utc_now()
                if row.expires_at <= now:
                    rejected = True
                elif row.revoked_at is not None:
                    user.auth_version += 1
                    await self.repository.revoke_all_user_tokens(db, user.id, now)
                    rejected = True
                else:
                    row.revoked_at = now
                    grant = await self._grant(db, user, row.family_id)
        if rejected:
            raise RefreshTokenInvalidError()
        return grant

    # 根据刷新令牌撤销当前浏览器会话的令牌族。
    async def logout(self, raw: str | None) -> None:
        async with self.factory() as db, db.begin():
            locator = await self.repository.get_refresh_token(db, digest(raw)) if raw else None
            if locator is not None:
                await self.repository.get_user_by_id_for_update(db, locator.user_id)
                await self.repository.revoke_family_tokens(
                    db, locator.user_id, locator.family_id, utc_now()
                )

    # 撤销用户所有浏览器会话，并更新认证版本使已有访问令牌失效。
    async def logout_all(self, user_id: int) -> None:
        async with self.factory() as db, db.begin():
            user = await self.repository.get_user_by_id_for_update(db, user_id)
            user.auth_version += 1
            await self.repository.revoke_all_user_tokens(db, user_id, utc_now())


# 按统一路径与安全属性写入仅浏览器可管理的刷新凭据。
def set_refresh_cookie(response: Response, raw: str) -> None:
    settings = get_settings()
    response.set_cookie(
        settings.auth_cookie_name,
        raw,
        max_age=settings.auth_refresh_days * 86400,
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="lax",
        path="/auth",
    )
    response.headers["Cache-Control"] = "no-store"


# 使用与写入一致的路径和属性清除刷新凭据。
def clear_refresh_cookie(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(
        settings.auth_cookie_name,
        path="/auth",
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="lax",
    )


auth_service = AuthService()
