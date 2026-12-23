"""封装知识库与成员授权的数据查询和持久化操作。"""

from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.auth.models import User
from backend.modules.knowledge.exceptions import (
    KnowledgeBaseNotFoundError,
    KnowledgePermissionDeniedError,
)
from backend.modules.knowledge.models import KnowledgeBase, KnowledgeMembership


# 生成带知识库前缀的唯一编号。
def make_kb_id() -> str:
    return "kb_" + uuid4().hex


class KnowledgeRepository:
    # 根据管理员角色或显式读取授权检查知识库权限。
    async def require_access(
        self,
        db: AsyncSession,
        kb_id: str,
        user,
        *,
        write: bool = False,
        manage: bool = False,
    ) -> tuple[KnowledgeBase, bool, bool]:
        kb = await db.get(KnowledgeBase, kb_id)
        if kb is None:
            raise KnowledgeBaseNotFoundError()
        membership = await db.get(KnowledgeMembership, (kb_id, user.id))
        # 包括导入的默认库在内，所有知识库都要求普通用户获得显式读取授权。
        # 库的所有者标记或历史写入授权不能使已降级的管理员
        # 继续保有知识库维护权限。
        administrator = user.role == "admin"
        can_read = administrator or membership is not None
        if not can_read:
            raise KnowledgeBaseNotFoundError()
        if (write or manage) and not administrator:
            raise KnowledgePermissionDeniedError()
        return kb, administrator, administrator

    # 读取并锁定知识库记录，保护并发的成员或目录变更。
    async def lock_base(self, db: AsyncSession, kb_id: str) -> None:
        await db.execute(select(KnowledgeBase).where(KnowledgeBase.id == kb_id).with_for_update())

    # 列出管理员可维护或普通用户已获读取授权的知识库。
    async def list_accessible_bases(self, db: AsyncSession, user) -> list[KnowledgeBase]:
        stmt = select(KnowledgeBase)
        if user.role != "admin":
            member_kb_ids = select(KnowledgeMembership.knowledge_base_id).where(
                KnowledgeMembership.user_id == user.id
            )
            stmt = stmt.where(KnowledgeBase.id.in_(member_kb_ids))
        stmt = stmt.order_by(KnowledgeBase.created_at, KnowledgeBase.id)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    # 写入新的知识库记录并刷新其数据库状态。
    def create_base(self, db: AsyncSession, *, name: str, owner_id: int) -> KnowledgeBase:
        kb = KnowledgeBase(id=make_kb_id(), name=name, owner_id=owner_id, visibility="private")
        db.add(kb)
        return kb

    # 关联用户记录，列出知识库中的授权成员与角色。
    async def list_members(
        self, db: AsyncSession, kb_id: str
    ) -> list[tuple[KnowledgeMembership, str]]:
        stmt = (
            select(KnowledgeMembership, User.username)
            .join(User, User.id == KnowledgeMembership.user_id)
            .where(KnowledgeMembership.knowledge_base_id == kb_id)
        )
        result = await db.execute(stmt)
        return list(result.all())

    # 根据用户名查找需要授权的目标用户。
    async def get_user_by_username(self, db: AsyncSession, username: str) -> User | None:
        stmt = select(User).where(User.username == username)
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    # 新增、更新或撤销指定成员的知识库授权。
    async def set_membership(
        self, db: AsyncSession, kb_id: str, user_id: int, role: str | None
    ) -> None:
        row = await db.get(KnowledgeMembership, (kb_id, user_id))
        if role is None:
            if row is not None:
                await db.delete(row)
        elif row is None:
            db.add(KnowledgeMembership(knowledge_base_id=kb_id, user_id=user_id, role=role))
        else:
            row.role = role
