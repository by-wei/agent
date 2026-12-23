"""定义知识库与成员授权的 HTTP 路由，完成依赖注入并调用服务层。"""

from fastapi import APIRouter, Depends

from backend.core.security import get_current_user
from backend.modules.auth.models import User
from backend.modules.knowledge.schemas import CreateKnowledgeBase, MembershipRequest
from backend.modules.knowledge.service import KnowledgeService, knowledge_service

router = APIRouter(prefix="/knowledge-bases", tags=["knowledge-bases"])


# 提供可被测试替换的知识库业务服务。
def get_knowledge_service() -> KnowledgeService:
    return knowledge_service


# 返回当前用户可访问的知识库及操作能力。
@router.get("")
async def list_bases(
    user: User = Depends(get_current_user),
    service: KnowledgeService = Depends(get_knowledge_service),
):
    return {"knowledge_bases": await service.list_bases(user)}


# 接收管理员请求并创建知识库。
@router.post("")
async def create_base(
    request: CreateKnowledgeBase,
    user: User = Depends(get_current_user),
    service: KnowledgeService = Depends(get_knowledge_service),
):
    return await service.create_base(user, request.name)


# 返回指定知识库的授权成员列表。
@router.get("/{kb_id}/members")
async def members(
    kb_id: str,
    user: User = Depends(get_current_user),
    service: KnowledgeService = Depends(get_knowledge_service),
):
    return {"members": await service.members(kb_id, user)}


# 按管理员请求更新或撤销成员授权。
@router.put("/{kb_id}/members")
async def set_member(
    kb_id: str,
    request: MembershipRequest,
    user: User = Depends(get_current_user),
    service: KnowledgeService = Depends(get_knowledge_service),
):
    await service.set_member(kb_id, user, request.username, request.role)
    return {"message": "成员权限已更新"}


# 返回当前应用的联网研究能力状态。
@router.get("/capabilities/web")
async def web_capability(
    user: User = Depends(get_current_user),
    service: KnowledgeService = Depends(get_knowledge_service),
):
    return service.web_capability()
