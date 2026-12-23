"""实现聊天会话与回答生成的业务规则，协调仓储与下层能力。"""

from backend.modules.chat.exceptions import WebResearchDisabledError


class ChatService:
    # 验证联网开关并生成用户可访问的知识库检索范围。
    async def authorize_scope(self, username: str, knowledge_base_ids=None, *, web_research=False):
        if web_research:
            from backend.agents.web_research import enabled

            if not enabled():
                raise WebResearchDisabledError()
        from backend.modules.documents.retrieval_scope import scope_for

        return await scope_for(username, knowledge_base_ids)

    # 复用已授权范围或现场授权，再调用非流式智能体回答。
    async def reply(
        self,
        message: str,
        username: str,
        session_id: str,
        *,
        knowledge_base_ids=None,
        web_research: bool = False,
        retrieval_scope=None,
    ):
        from backend.agents.orchestrator import chat_with_agent

        scope = retrieval_scope or await self.authorize_scope(
            username, knowledge_base_ids, web_research=web_research
        )
        return await chat_with_agent(
            message, username, session_id, retrieval_scope=scope, web_research=web_research
        )

    # 传递授权范围、上下文和持久化选项，逐步转发智能体事件。
    async def stream(
        self,
        message: str,
        username: str,
        session_id: str,
        *,
        knowledge_base_ids=None,
        web_research: bool = False,
        retrieval_scope=None,
        prepared_messages=None,
        persist_reply: bool = True,
    ):
        from backend.agents.orchestrator import chat_with_agent_stream

        scope = retrieval_scope or await self.authorize_scope(
            username, knowledge_base_ids, web_research=web_research
        )
        async for chunk in chat_with_agent_stream(
            message,
            username,
            session_id,
            retrieval_scope=scope,
            web_research=web_research,
            prepared_messages=prepared_messages,
            persist_reply=persist_reply,
        ):
            yield chunk
