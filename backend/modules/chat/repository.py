"""封装聊天会话与回答生成的数据查询和持久化操作。"""

import json

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from sqlalchemy import func, select

from backend.common.time import utc_iso, utc_now
from backend.infra.cache import cache
from backend.infra.database import AsyncSessionLocal
from backend.modules.auth.models import User
from backend.modules.chat.models import ChatMessage, ChatSession


class ConversationStorage:
    """对话存储（MySQL + Redis）。"""

    # 生成同时包含用户名与会话编号的消息缓存键。
    @staticmethod
    def _messages_cache_key(user_name: str, session_id: str) -> str:
        identity = json.dumps([user_name, session_id], ensure_ascii=False)
        return f"chat_messages:v3:{identity}"

    # 生成当前用户的会话列表缓存键。
    @staticmethod
    def _sessions_cache_key(user_name: str) -> str:
        return f"chat_sessions:v2:{user_name}"

    # 按角色将原始记录还原为模型消息对象。
    @staticmethod
    def _to_langchain_messages(records: list[dict]) -> list:
        messages = []
        for msg_data in records:
            msg_type = msg_data.get("type")
            content = msg_data.get("content", "")
            if msg_type == "human":
                messages.append(HumanMessage(content=content))
            elif msg_type == "ai":
                messages.append(AIMessage(content=content))
            elif msg_type == "system":
                messages.append(SystemMessage(content=content))
        return messages

    # 按用户与会话编号读取记录，按需创建或加锁。
    async def _find_session(
        self,
        db,
        user_name: str,
        session_id: str,
        *,
        create: bool = False,
        lock: bool = False,
    ):
        user_stmt = select(User).where(User.username == user_name)
        if lock:
            user_stmt = user_stmt.with_for_update()
        user_result = await db.execute(user_stmt)
        user = user_result.scalar_one_or_none()
        if user is None:
            raise ValueError("用户不存在")

        session_stmt = select(ChatSession).where(
            ChatSession.user_id == user.id,
            ChatSession.session_id == session_id,
        )
        if lock:
            session_stmt = session_stmt.with_for_update()
        session_result = await db.execute(session_stmt)
        session = session_result.scalar_one_or_none()
        if session is None and create:
            session = ChatSession(
                user_id=user.id,
                session_id=session_id,
                metadata_json={},
            )
            db.add(session)
            await db.flush()
        return session

    # 持久化用户或助手原文与检索追踪，并使关联缓存失效。
    async def append_message(
        self,
        user_name: str,
        session_id: str,
        message,
        rag_trace: dict | None = None,
    ) -> int:
        if message.type not in {"human", "ai"}:
            raise ValueError("原始聊天记录只接受 human 或 ai 消息")

        async with AsyncSessionLocal() as db:
            session = await self._find_session(
                db,
                user_name,
                session_id,
                create=message.type == "human",
                lock=True,
            )
            if session is None:
                raise ValueError("会话不存在或已被删除")

            now = utc_now()
            row = ChatMessage(
                session_ref_id=session.id,
                message_type=message.type,
                content=str(message.content),
                timestamp=now,
                rag_trace=rag_trace,
            )
            db.add(row)
            session.updated_at = now
            await db.flush()
            message_id = row.id
            await db.commit()

        await cache.adelete(self._messages_cache_key(user_name, session_id))
        await cache.adelete(self._sessions_cache_key(user_name))
        return message_id

    # 从会话元数据中解析累计摘要及其覆盖游标。
    @staticmethod
    def _context_summary(metadata: dict | None) -> dict:
        summary = (metadata or {}).get("context_summary")
        if isinstance(summary, dict):
            text = summary.get("text")
            through_id = summary.get("through_message_id")
            if (
                isinstance(text, str)
                and text.strip()
                and type(through_id) is int
                and through_id > 0
            ):
                return {"text": text, "through_message_id": through_id}
        return {"text": "", "through_message_id": 0}

    # 读取指定消息之前的摘要和原文，供本轮上下文构造使用。
    async def load_context_state(
        self,
        user_name: str,
        session_id: str,
        before_message_id: int,
    ) -> tuple[dict, list[dict]]:
        async with AsyncSessionLocal() as db:
            session = await self._find_session(db, user_name, session_id)
            if session is None:
                return self._context_summary(None), []

            summary = self._context_summary(session.metadata_json)
            through_id = summary["through_message_id"]
            if through_id:
                boundary_stmt = select(ChatMessage.id).where(
                    ChatMessage.session_ref_id == session.id,
                    ChatMessage.id == through_id,
                    ChatMessage.id < before_message_id,
                    ChatMessage.message_type == "ai",
                )
                boundary = (await db.execute(boundary_stmt)).scalar_one_or_none()
                if boundary is None:
                    summary = self._context_summary(None)
                    through_id = 0

            msg_stmt = (
                select(ChatMessage)
                .where(
                    ChatMessage.session_ref_id == session.id,
                    ChatMessage.id > through_id,
                    ChatMessage.id < before_message_id,
                )
                .order_by(ChatMessage.id.asc())
            )
            rows = (await db.execute(msg_stmt)).scalars().all()
            records = [
                {"id": row.id, "type": row.message_type, "content": row.content} for row in rows
            ]
            return summary, records

    # 比较预期覆盖游标后更新摘要，拒绝过期的并发写入。
    async def save_context_summary(
        self,
        user_name: str,
        session_id: str,
        text: str,
        through_message_id: int,
        expected_through_message_id: int,
    ) -> bool:
        text = text.strip()
        if not text:
            raise ValueError("摘要不能为空")
        async with AsyncSessionLocal() as db:
            session = await self._find_session(db, user_name, session_id, lock=True)
            if session is None:
                return False
            current_id = self._context_summary(session.metadata_json)["through_message_id"]
            if current_id != expected_through_message_id:
                return False
            if through_message_id <= current_id:
                return False

            boundary_stmt = select(ChatMessage.id).where(
                ChatMessage.session_ref_id == session.id,
                ChatMessage.id == through_message_id,
                ChatMessage.message_type == "ai",
            )
            boundary = (await db.execute(boundary_stmt)).scalar_one_or_none()
            if boundary is None:
                raise ValueError("摘要覆盖位置不是有效的会话边界")

            metadata = dict(session.metadata_json or {})
            metadata["context_summary"] = {
                "text": text,
                "through_message_id": through_message_id,
            }
            session.metadata_json = metadata
            await db.commit()
        await cache.adelete(self._sessions_cache_key(user_name))
        return True

    # 读取会话消息并转换为模型消息列表。
    async def load(self, user_name: str, session_id: str) -> list:
        return self._to_langchain_messages(await self.get_session_messages(user_name, session_id))

    # 从会话详细列表中提取历史会话编号。
    async def list_sessions(self, user_name: str) -> list:
        return [item["session_id"] for item in await self.list_session_infos(user_name)]

    # 优先使用缓存，否则查询当前用户会话及最后消息信息。
    async def list_session_infos(self, user_name: str) -> list[dict]:
        cached = await cache.aget_json(self._sessions_cache_key(user_name))
        if cached is not None:
            return cached

        async with AsyncSessionLocal() as db:
            user_result = await db.execute(select(User).where(User.username == user_name))
            user = user_result.scalar_one_or_none()
            if not user:
                return []

            sessions_result = await db.execute(
                select(ChatSession)
                .where(ChatSession.user_id == user.id)
                .order_by(ChatSession.updated_at.desc())
            )
            sessions = sessions_result.scalars().all()
            result = []
            for s in sessions:
                count_result = await db.execute(
                    select(func.count())
                    .select_from(ChatMessage)
                    .where(ChatMessage.session_ref_id == s.id)
                )
                count = count_result.scalar_one()
                result.append(
                    {
                        "session_id": s.session_id,
                        "updated_at": utc_iso(s.updated_at),
                        "message_count": count,
                    }
                )
            await cache.aset_json(self._sessions_cache_key(user_name), result)
            return result

    # 读取会话原始消息及检索追踪，缓存结果以减少重复查询。
    async def get_session_messages(self, user_name: str, session_id: str) -> list[dict]:
        cached = await cache.aget_json(self._messages_cache_key(user_name, session_id))
        if cached is not None:
            return cached

        async with AsyncSessionLocal() as db:
            user_result = await db.execute(select(User).where(User.username == user_name))
            user = user_result.scalar_one_or_none()
            if not user:
                return []
            session_result = await db.execute(
                select(ChatSession).where(
                    ChatSession.user_id == user.id,
                    ChatSession.session_id == session_id,
                )
            )
            session = session_result.scalar_one_or_none()
            if not session:
                return []

            rows_result = await db.execute(
                select(ChatMessage)
                .where(ChatMessage.session_ref_id == session.id)
                .order_by(ChatMessage.id.asc())
            )
            rows = rows_result.scalars().all()
            result = [
                {
                    "id": row.id,
                    "type": row.message_type,
                    "content": row.content,
                    "timestamp": utc_iso(row.timestamp),
                    "rag_trace": row.rag_trace,
                }
                for row in rows
            ]
            await cache.aset_json(self._messages_cache_key(user_name, session_id), result)
            return result

    # 删除指定用户拥有的会话，并清理消息与列表缓存。
    async def delete_session(self, user_name: str, session_id: str) -> bool:
        async with AsyncSessionLocal() as db:
            user_result = await db.execute(select(User).where(User.username == user_name))
            user = user_result.scalar_one_or_none()
            if not user:
                return False
            session_result = await db.execute(
                select(ChatSession).where(
                    ChatSession.user_id == user.id,
                    ChatSession.session_id == session_id,
                )
            )
            session = session_result.scalar_one_or_none()
            if not session:
                return False

            await db.delete(session)
            await db.commit()
            await cache.adelete(self._messages_cache_key(user_name, session_id))
            await cache.adelete(self._sessions_cache_key(user_name))
            return True


storage = ConversationStorage()
