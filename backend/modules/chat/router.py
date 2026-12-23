"""定义聊天会话与回答生成的 HTTP 路由，完成依赖注入并调用服务层。"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from backend.core.security import get_current_user
from backend.modules.auth.models import User
from backend.modules.chat.exceptions import SessionNotFoundError
from backend.modules.chat.repository import ConversationStorage, storage
from backend.modules.chat.schemas import (
    ChatRequest,
    ChatResponse,
    SessionDeleteResponse,
    SessionInfo,
    SessionListResponse,
    SessionMessagesResponse,
)
from backend.modules.chat.service import ChatService

router = APIRouter(tags=["chat"])


# 提供可被测试替换的聊天业务服务。
def get_chat_service() -> ChatService:
    return ChatService()


# 从应用状态取得生成任务管理器。
def get_chat_runs(request: Request):
    return request.app.state.chat_runs


# 提供会话存储依赖，用于历史查询与删除。
def get_conversation_store() -> ConversationStorage:
    return storage


# 在生成任务启动前完成知识库与联网研究授权。
async def get_authorized_chat_scope(
    request: ChatRequest,
    user: User = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
):
    return await service.authorize_scope(
        user.username,
        request.knowledge_base_ids,
        web_research=request.web_research,
    )


# 使用既有事件格式与响应头包装服务端事件流。
def stream_response(events):
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# 读取当前用户会话的消息及正在运行的回答快照。
@router.get("/sessions/{session_id}", response_model=SessionMessagesResponse)
async def get_session_messages(
    session_id: str,
    current_user: User = Depends(get_current_user),
    runs=Depends(get_chat_runs),
):
    return SessionMessagesResponse(**await runs.session(current_user.id, session_id))


# 列出当前用户拥有的历史会话。
@router.get("/sessions", response_model=SessionListResponse)
async def list_sessions(
    current_user: User = Depends(get_current_user),
    store: ConversationStorage = Depends(get_conversation_store),
):
    sessions = [
        SessionInfo(**item) for item in await store.list_session_infos(current_user.username)
    ]
    return SessionListResponse(
        sessions=sorted(sessions, key=lambda item: item.updated_at, reverse=True)
    )


# 先取消会话中的生成任务，再删除当前用户的会话记录。
@router.delete("/sessions/{session_id}", response_model=SessionDeleteResponse)
async def delete_session(
    session_id: str,
    current_user: User = Depends(get_current_user),
    store: ConversationStorage = Depends(get_conversation_store),
    runs=Depends(get_chat_runs),
):
    await runs.cancel_session(current_user.id, session_id)
    if not await store.delete_session(current_user.username, session_id):
        raise SessionNotFoundError()
    return SessionDeleteResponse(session_id=session_id, message="成功删除会话")


# 执行普通聊天并将回答与检索追踪映射为既有响应结构。
@router.post("/chat", response_model=ChatResponse)
async def chat_endpoint(
    request: ChatRequest,
    current_user: User = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
    scope=Depends(get_authorized_chat_scope),
):
    options = (
        {"knowledge_base_ids": request.knowledge_base_ids, "web_research": request.web_research}
        if request.knowledge_base_ids is not None or request.web_research
        else {}
    )
    if scope is not None:
        options["retrieval_scope"] = scope
    response = await service.reply(
        request.message, current_user.username, request.session_id or "default_session", **options
    )
    return (
        ChatResponse(**response) if isinstance(response, dict) else ChatResponse(response=response)
    )


# 创建独立持久生成任务，并向浏览器订阅该任务事件。
@router.post("/chat/stream", response_class=StreamingResponse)
async def chat_stream_endpoint(
    request: ChatRequest,
    current_user: User = Depends(get_current_user),
    service: ChatService = Depends(get_chat_service),
    scope=Depends(get_authorized_chat_scope),
    runs=Depends(get_chat_runs),
):
    options = (
        {"knowledge_base_ids": request.knowledge_base_ids, "web_research": request.web_research}
        if request.knowledge_base_ids is not None or request.web_research
        else {}
    )
    if scope is not None:
        options["retrieval_scope"] = scope

    run_id = await runs.start(current_user, request, service.stream, options)
    return stream_response(runs.events(current_user.id, run_id))


# 校验任务归属后恢复订阅已有生成任务。
@router.get("/chat/runs/{run_id}/events")
async def resume_chat(
    run_id: str, user: User = Depends(get_current_user), runs=Depends(get_chat_runs)
):
    await runs.snapshot(user.id, run_id)
    return stream_response(runs.events(user.id, run_id, resume=True))


# 主动取消当前用户的指定生成任务。
@router.post("/chat/runs/{run_id}/cancel")
async def cancel_chat(
    run_id: str, user: User = Depends(get_current_user), runs=Depends(get_chat_runs)
):
    return await runs.cancel(user.id, run_id)
