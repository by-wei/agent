"""封装身份认证与浏览器会话的数据查询和持久化操作。"""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.auth.models import RefreshToken, User


class AuthRepository:
    # 写入新用户并刷新主键，将用户名唯一性冲突交由上层处理。
    async def create_user(
        self,
        db: AsyncSession,
        *,
        username: str,
        password_hash: str,
        role: str,
    ) -> User:
        user = User(
            username=username,
            password_hash=password_hash,
            role=role,
            auth_version=0,
        )
        db.add(user)
        await db.flush()
        return user

    # 按用户名读取并锁定用户记录，供认证状态变更使用。
    async def get_user_by_username_for_update(self, db: AsyncSession, username: str) -> User | None:
        stmt = select(User).where(User.username == username).with_for_update()
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    # 按用户编号读取并锁定用户记录。
    async def get_user_by_id_for_update(self, db: AsyncSession, user_id: int) -> User:
        stmt = select(User).where(User.id == user_id).with_for_update()
        result = await db.execute(stmt)
        return result.scalar_one()

    # 按摘要查询刷新令牌记录，不读取或保存令牌明文。
    async def get_refresh_token(self, db: AsyncSession, token_hash: str) -> RefreshToken | None:
        return await db.get(RefreshToken, token_hash)

    # 读取并锁定刷新令牌，防止并发轮换同一凭据。
    async def get_refresh_token_for_update(self, db: AsyncSession, token_hash: str) -> RefreshToken:
        stmt = (
            select(RefreshToken)
            .where(RefreshToken.token_hash == token_hash)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        result = await db.execute(stmt)
        return result.scalar_one()

    # 保存刷新令牌摘要、所属用户、令牌族与到期时间。
    def add_refresh_token(
        self,
        db: AsyncSession,
        *,
        token_hash: str,
        user_id: int,
        family_id: str,
        expires_at: datetime,
    ) -> RefreshToken:
        token = RefreshToken(
            token_hash=token_hash,
            user_id=user_id,
            family_id=family_id,
            expires_at=expires_at,
        )
        db.add(token)
        return token

    # 撤销指定用户的全部有效刷新凭据。
    async def revoke_all_user_tokens(
        self, db: AsyncSession, user_id: int, revoked_at: datetime
    ) -> None:
        await db.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=revoked_at)
        )

    # 撤销同一浏览器令牌族中的刷新凭据。
    async def revoke_family_tokens(
        self, db: AsyncSession, user_id: int, family_id: str, revoked_at: datetime
    ) -> None:
        await db.execute(
            update(RefreshToken)
            .where(
                RefreshToken.user_id == user_id,
                RefreshToken.family_id == family_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=revoked_at)
        )
