# 文件用途：提供密码校验、访问令牌签发、当前用户解析和管理员权限依赖。

import asyncio
import base64
import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.common.time import utc_now
from backend.core.config import get_settings
from backend.infra.database import get_session
from backend.modules.auth.models import RefreshToken, User

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")


# 按密码摘要格式验证输入密码，并兼容已有的旧摘要格式。
def verify_password(plain_password: str, password_hash: str) -> bool:
    if not plain_password or not password_hash:
        return False

    # 当前格式依次保存算法、迭代次数、盐值编码和摘要编码。
    if password_hash.startswith("pbkdf2_sha256$"):
        try:
            _, rounds, salt_b64, digest_b64 = password_hash.split("$", 3)
            salt = base64.b64decode(salt_b64.encode("ascii"))
            expected = base64.b64decode(digest_b64.encode("ascii"))
            calculated = hashlib.pbkdf2_hmac(
                "sha256",
                plain_password.encode("utf-8"),
                salt,
                int(rounds),
            )
            return hmac.compare_digest(calculated, expected)
        except Exception:
            return False

    # 兼容历史数据库中已有的密码摘要格式。
    if password_hash.startswith("$2") or password_hash.startswith("$bcrypt"):
        try:
            from passlib.context import CryptContext

            legacy_context = CryptContext(schemes=["bcrypt_sha256", "bcrypt"], deprecated="auto")
            return legacy_context.verify(plain_password, password_hash)
        except Exception:
            return False

    return False


# 使用随机盐与配置的迭代次数生成可保存的密码摘要。
def get_password_hash(password: str) -> str:
    if not password:
        raise ValueError("password is required")

    salt = os.urandom(16)  # 1. 生成 16 字节的随机盐
    digest = hashlib.pbkdf2_hmac(  # 2. PBKDF2 计算哈希
        "sha256",  # 哈希算法
        password.encode("utf-8"),  # 原始密码转为字节
        salt,  # 盐值
        get_settings().password_pbkdf2_rounds,  # 迭代次数
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")  # 3. 盐值 Base64 编码
    digest_b64 = base64.b64encode(digest).decode("ascii")  # 4. 哈希值 Base64 编码
    return f"pbkdf2_sha256${get_settings().password_pbkdf2_rounds}${salt_b64}${digest_b64}"  # 5. 格式化输出


# 签发包含用户、角色、认证版本和刷新令牌族标识的访问令牌。
def create_access_token(
    username: str, role: str, *, auth_version: int = 0, family_id: str = ""
) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=get_settings().jwt_expire_minutes)
    # 令牌族与认证版本使退出和撤销可以及时影响尚未到期的访问令牌。
    payload = {
        "sub": username,
        "role": role,
        "exp": expire,
        "iat": datetime.now(timezone.utc),
        "jti": os.urandom(16).hex(),
        "ver": auth_version,
        "fid": family_id,
    }
    return jwt.encode(payload, get_settings().signing_key(), algorithm=get_settings().jwt_algorithm)


# 验证用户身份
async def authenticate_user(db: AsyncSession, username: str, password: str) -> User | None:
    result = await db.execute(select(User).where(User.username == username))
    user = result.scalar_one_or_none()
    if not user:
        return None
    if not await asyncio.to_thread(verify_password, password, user.password_hash):
        return None
    return user


# 获取当前用户
async def get_current_user(
    token: str = Depends(oauth2_scheme), db: AsyncSession = Depends(get_session)
) -> User:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="无效或过期的认证令牌",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(
            token, get_settings().signing_key(), algorithms=[get_settings().jwt_algorithm]
        )
        username = payload.get("sub")
        if (
            not username
            or not payload.get("fid")
            or not payload.get("jti")
            or not payload.get("iat")
            or not isinstance(payload.get("ver"), int)
        ):
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    result = await db.execute(select(User).where(User.username == username))
    user = result.scalar_one_or_none()
    if not user or user.auth_version != payload["ver"]:
        raise credentials_exception
    # 访问令牌所属浏览器族必须仍有有效刷新凭据，撤销后立即拒绝访问。
    token_stmt = (
        select(RefreshToken.token_hash)
        .where(
            RefreshToken.user_id == user.id,
            RefreshToken.family_id == payload["fid"],
            RefreshToken.revoked_at.is_(None),
            RefreshToken.expires_at > utc_now(),
        )
        .limit(1)
    )
    active = (await db.execute(token_stmt)).scalar_one_or_none()
    if active is None:
        raise credentials_exception
    return user


# 检查当前用户的管理员角色，权限不足时拒绝请求。
def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="管理员权限不足")
    return current_user


# 角色判断
def resolve_role(requested_role: str | None, admin_code: str | None) -> str:
    role = (requested_role or "user").strip().lower()
    if role != "admin":
        return "user"
    invite = get_settings().admin_invite_code.get_secret_value()
    if invite and hmac.compare_digest(admin_code or "", invite):
        return "admin"
    raise HTTPException(status_code=403, detail="管理员邀请码错误")
