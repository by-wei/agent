"""实现知识库与成员授权的业务规则，协调仓储与下层能力。"""

from backend.infra.database import AsyncSessionLocal
from backend.modules.knowledge.exceptions import (
    KnowledgePermissionDeniedError,
    KnowledgeUserNotFoundError,
    KnowledgeValidationError,
)
from backend.modules.knowledge.repository import KnowledgeRepository


class KnowledgeService:
    # 注入数据库会话工厂与知识库仓储。
    def __init__(
        self,
        factory=AsyncSessionLocal,
        repository: KnowledgeRepository | None = None,
    ):
        self.factory = factory
        self.repository = repository or KnowledgeRepository()

    # 统一委托仓储检查知识库的读取或管理权限。
    async def base(self, db, kb_id: str, user, *, write: bool = False, manage: bool = False):
        return await self.repository.require_access(db, kb_id, user, write=write, manage=manage)

    # 列出可访问知识库并附加当前用户可用的操作能力。
    async def list_bases(self, user) -> list[dict]:
        async with self.factory() as db:
            rows = await self.repository.list_accessible_bases(db, user)
            result = []
            for kb in rows:
                _, write, manage = await self.repository.require_access(db, kb.id, user)
                result.append(
                    {
                        "id": kb.id,
                        "name": kb.name,
                        "visibility": kb.visibility,
                        "can_write": write,
                        "can_manage": manage,
                        "owner_id": kb.owner_id,
                    }
                )
            return result

    # 限制管理员创建知识库，并校验名称后持久化。
    async def create_base(self, user, name: str) -> dict:
        if user.role != "admin":
            raise KnowledgePermissionDeniedError("仅管理员可创建知识库")
        name = name.strip()
        if not name or len(name) > 150:
            raise KnowledgeValidationError("知识库名称无效")
        async with self.factory() as db, db.begin():
            kb = self.repository.create_base(db, name=name, owner_id=user.id)
            return {
                "id": kb.id,
                "name": kb.name,
                "visibility": "private",
                "can_write": True,
                "can_manage": True,
                "owner_id": user.id,
            }

    # 在管理员权限检查后列出知识库授权成员。
    async def members(self, kb_id: str, user) -> list[dict]:
        async with self.factory() as db:
            await self.repository.require_access(db, kb_id, user, manage=True)
            rows = await self.repository.list_members(db, kb_id)
            return [{"username": name, "role": membership.role} for membership, name in rows]

    # 校验管理员、目标用户与角色，更新或撤销读取授权。
    async def set_member(self, kb_id: str, user, username: str, role: str | None) -> None:
        if role not in {"reader", None}:
            raise KnowledgeValidationError("普通用户只支持检索授权")
        async with self.factory() as db, db.begin():
            kb, _, _ = await self.repository.require_access(db, kb_id, user, manage=True)
            target = await self.repository.get_user_by_username(db, username)
            if target is None:
                raise KnowledgeUserNotFoundError()
            if target.id == kb.owner_id:
                raise KnowledgeValidationError("不能修改知识库所有者权限")
            await self.repository.set_membership(db, kb_id, target.id, role)

    # 返回联网研究是否已配置可用，供前端控制入口。
    def web_capability(self) -> dict:
        from backend.agents.web_research import enabled

        return {"enabled": enabled(), "provider": "tavily"}


knowledge_service = KnowledgeService()
