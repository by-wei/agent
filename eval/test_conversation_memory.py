r"""会话原文与摘要分离的回归测试。

运行：.venv\Scripts\python.exe -m unittest eval.test_conversation_memory -v
使用内存 SQLite 执行实际 ORM 查询；同步会话经轻量异步适配，
不验证 asyncmy 驱动或 MySQL 行锁，不连接项目数据库、Redis 或模型服务。
"""

import asyncio
import copy
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from backend.agents import orchestrator as subject
from backend.common.models import Base
from backend.modules.auth.models import User
from backend.modules.chat import repository as memory
from backend.modules.chat.models import ChatMessage, ChatSession


class AsyncSessionAdapter:
    # 初始化测试替身所需的记录、状态与注入依赖。
    def __init__(self, factory):
        self.session = factory()

    # 进入异步测试上下文并返回包装后的会话。
    async def __aenter__(self):
        return self

    # 退出异步测试上下文并关闭底层会话。
    async def __aexit__(self, *exc_info):
        self.session.close()

    # 通过测试会话执行查询，提供与真实异步会话一致的接口。
    async def execute(self, statement):
        return self.session.execute(statement)

    # 向测试会话登记待持久化记录。
    def add(self, row):
        self.session.add(row)

    # 刷新测试会话，使新增记录可供后续查询。
    async def flush(self):
        self.session.flush()

    # 提交测试事务，模拟真实存储的可见状态。
    async def commit(self):
        self.session.commit()

    # 从测试会话删除指定记录。
    async def delete(self, row):
        self.session.delete(row)


class MemoryCache:
    # 初始化测试替身所需的记录、状态与注入依赖。
    def __init__(self):
        self.data = {}

    # 从内存替身中读取结构化缓存。
    async def aget_json(self, key):
        return copy.deepcopy(self.data.get(key))

    # 将结构化数据保存到内存缓存替身。
    async def aset_json(self, key, value):
        self.data[key] = copy.deepcopy(value)

    # 从内存替身中删除指定缓存键。
    async def adelete(self, key):
        self.data.pop(key, None)


class ConversationMemoryTests(unittest.IsolatedAsyncioTestCase):
    # 创建临时数据库与模型替身，并登记测试结束时的清理操作。
    def setUp(self):
        self.engine = create_engine("sqlite://")

        # 在测试数据库连接创建时启用外键校验。
        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

        Base.metadata.create_all(self.engine)
        self.factory = sessionmaker(self.engine, expire_on_commit=False)
        self.addCleanup(self.engine.dispose)
        with self.factory() as db:
            db.add_all(
                [
                    User(username="alice", password_hash="test"),
                    User(username="bob", password_hash="test"),
                ]
            )
            db.commit()

        self.cache = MemoryCache()
        self.summary_model = types.SimpleNamespace(
            ainvoke=AsyncMock(return_value=AIMessage(content="累计摘要一")),
        )

        # 按用例预设逐步输出模型事件，避免真实模型调用。
        async def stream(*args, **kwargs):
            yield AIMessageChunk(content="流式"), {}
            yield AIMessageChunk(content="回答"), {}

        self.agent = types.SimpleNamespace(
            invoke=Mock(return_value={"messages": [AIMessage(content="普通回答")]}),
            astream=stream,
        )
        self.trace = {"tool_used": True, "tool_name": "test_search"}
        for name, value in {
            "AsyncSessionLocal": lambda: AsyncSessionAdapter(self.factory),
            "cache": self.cache,
            "storage": memory.ConversationStorage(),
            "get_chat_model": lambda role="summary": self.summary_model,
            "get_agent": lambda: self.agent,
            "CONTEXT_MAX_MESSAGES": 6,
            "CONTEXT_KEEP_RECENT": 2,
            "get_last_rag_context": Mock(return_value={"rag_trace": self.trace}),
            "reset_tool_call_guards": Mock(),
            "set_rag_step_queue": Mock(),
        }.items():
            self.enterContext(
                patch.object(
                    memory if name in {"AsyncSessionLocal", "cache"} else subject, name, value
                )
            )

    # 从测试数据库读取原始消息，核对持久化结果。
    def rows(self, user="alice", session="s"):
        with self.factory() as db:
            rows = (
                db.execute(
                    select(ChatMessage)
                    .join(ChatSession)
                    .join(User)
                    .where(
                        User.username == user,
                        ChatSession.session_id == session,
                    )
                    .order_by(ChatMessage.id)
                )
                .scalars()
                .all()
            )
            return [
                {
                    "id": row.id,
                    "type": row.message_type,
                    "content": row.content,
                    "timestamp": row.timestamp,
                    "rag_trace": copy.deepcopy(row.rag_trace),
                }
                for row in rows
            ]

    # 读取测试会话的元数据，核对摘要与覆盖游标。
    def metadata(self, user="alice", session="s"):
        with self.factory() as db:
            value = db.execute(
                select(ChatSession.metadata_json)
                .join(User)
                .where(
                    User.username == user,
                    ChatSession.session_id == session,
                )
            ).scalar_one()
            return copy.deepcopy(value)

    # 向临时数据库写入本用例需要的初始用户与业务记录。
    async def seed(self, turns, user="alice", session="s"):
        for index in range(turns):
            await subject.storage.append_message(
                user,
                session,
                HumanMessage(content=f"旧问题{index}"),
            )
            await subject.storage.append_message(
                user,
                session,
                AIMessage(content=f"旧回答{index}"),
                rag_trace={"original_trace": index},
            )

    # 验证上下文压缩保留所有原始消息及其检索追踪。
    async def test_compression_keeps_all_original_rows_and_trace(self):
        await self.seed(4)
        before = self.rows()
        # 预先填充完整历史缓存，模型上下文仍应读取独立摘要。
        await subject.storage.get_session_messages("alice", "s")
        await subject.chat_with_agent("第五轮", "alice", "s")
        after = self.rows()
        self.assertEqual(len(after), 10)
        self.assertEqual(after[:8], before)
        self.assertEqual(after[-1]["rag_trace"], self.trace)
        self.assertNotIn("system", [row["type"] for row in after])
        summary = self.metadata()["context_summary"]
        self.assertEqual(summary["through_message_id"], before[5]["id"])
        messages = self.agent.invoke.call_args.args[0]["messages"]
        self.assertEqual([msg.type for msg in messages], ["system", "human", "ai", "human"])
        self.assertEqual(messages[-1].content, "第五轮")
        history = await subject.storage.get_session_messages("alice", "s")
        self.assertEqual(len(history), 10)
        self.assertEqual(history[0]["id"], before[0]["id"])
        sessions = await subject.storage.list_session_infos("alice")
        self.assertEqual(sessions[0]["message_count"], 10)

    # 验证下一次压缩会纳入上一份累计摘要。
    async def test_next_compression_includes_previous_summary(self):
        self.summary_model.ainvoke.side_effect = [
            AIMessage(content="累计摘要一"),
            AIMessage(content="累计摘要二"),
        ]
        for index in range(8):
            await subject.chat_with_agent(f"问题{index}", "alice", "s")
        self.assertEqual(len(self.rows()), 16)
        self.assertEqual(self.summary_model.ainvoke.await_count, 2)
        second_prompt = self.summary_model.ainvoke.await_args_list[1].args[0]
        self.assertIn("累计摘要一", second_prompt)
        self.assertIn("用户：问题3", second_prompt)
        self.assertNotIn("用户：问题0", second_prompt)
        self.assertEqual(self.metadata()["context_summary"]["text"], "累计摘要二")

    # 验证重新加载后保留元数据并恢复上下文。
    async def test_metadata_preserved_and_context_restored_after_reload(self):
        await self.seed(4)
        with self.factory() as db:
            session = db.execute(select(ChatSession)).scalar_one()
            session.metadata_json = {"title": "原有标题", "custom": {"enabled": True}}
            db.commit()
        await subject.chat_with_agent("第五轮", "alice", "s")
        self.assertEqual(self.metadata()["title"], "原有标题")
        self.assertEqual(self.metadata()["custom"], {"enabled": True})
        self.cache.data.clear()
        subject.storage = memory.ConversationStorage()
        messages = await subject.prepare_chat_messages("继续", "alice", "s")
        self.assertEqual(messages[0].type, "system")
        self.assertIn("累计摘要一", messages[0].content)
        self.assertEqual(messages[-1].content, "继续")
        self.assertEqual(self.summary_model.ainvoke.await_count, 1)

    # 验证摘要失败不会丢弃原文或推进覆盖游标。
    async def test_summary_failure_does_not_discard_originals_or_advance_cursor(self):
        await self.seed(4)
        before = self.rows()
        self.summary_model.ainvoke.side_effect = RuntimeError("summary unavailable")
        with self.assertLogs(subject.logger, level="ERROR"):
            messages = await subject.prepare_chat_messages("新问题", "alice", "s")
        self.assertEqual(len(messages), 9)
        self.assertEqual(self.rows()[:8], before)
        self.assertNotIn("context_summary", self.metadata())

    # 验证空摘要不会推进覆盖游标。
    async def test_blank_summary_does_not_advance_cursor(self):
        await self.seed(4)
        self.summary_model.ainvoke.return_value = AIMessage(content=" ")
        with self.assertLogs(subject.logger, level="ERROR"):
            await subject.prepare_chat_messages("新问题", "alice", "s")
        self.assertNotIn("context_summary", self.metadata())
        self.assertEqual(len(self.rows()), 9)

    # 验证过期的并发摘要更新被拒绝。
    async def test_stale_summary_update_is_rejected(self):
        await self.seed(4)
        rows = self.rows()
        first = await subject.storage.save_context_summary(
            "alice",
            "s",
            "较新摘要",
            rows[5]["id"],
            0,
        )
        stale = await subject.storage.save_context_summary(
            "alice",
            "s",
            "较旧摘要",
            rows[3]["id"],
            0,
        )
        self.assertTrue(first)
        self.assertFalse(stale)
        self.assertEqual(self.metadata()["context_summary"]["text"], "较新摘要")

    # 验证不同用户及其摘要覆盖范围彼此隔离。
    async def test_users_and_summary_boundaries_are_isolated(self):
        await self.seed(1, "alice")
        await self.seed(1, "bob")
        bob_rows = self.rows("bob")
        with self.assertRaisesRegex(ValueError, "会话边界"):
            await subject.storage.save_context_summary(
                "alice",
                "s",
                "不能引用其他用户",
                bob_rows[1]["id"],
                0,
            )
        alice = await subject.storage.get_session_messages("alice", "s")
        bob = await subject.storage.get_session_messages("bob", "s")
        self.assertNotEqual(alice[0]["id"], bob[0]["id"])
        self.assertNotEqual(
            subject.storage._messages_cache_key("a:b", "c"),
            subject.storage._messages_cache_key("a", "b:c"),
        )

    # 验证兼容历史系统摘要且不拆分最近的对话轮次。
    async def test_legacy_system_summary_kept_without_splitting_recent_turn(self):
        await self.seed(4)
        with self.factory() as db:
            first = db.execute(select(ChatMessage).order_by(ChatMessage.id)).scalars().first()
            # 模拟旧版摘要消息，保留原行，不将其误标为助手原话。
            first.message_type = "system"
            first.content = "旧版历史摘要"
            db.commit()
        messages = await subject.prepare_chat_messages("继续", "alice", "s")
        self.assertEqual([msg.type for msg in messages], ["system", "human", "ai", "human"])
        self.assertIn("历史摘要：旧版历史摘要", self.summary_model.ainvoke.await_args.args[0])
        self.assertEqual(self.rows()[0]["type"], "system")

    # 验证模型失败后仍保留用户原始消息。
    async def test_model_failure_keeps_user_message(self):
        self.agent.invoke.side_effect = RuntimeError("model unavailable")
        with self.assertRaisesRegex(RuntimeError, "model unavailable"):
            await subject.chat_with_agent("用户原话", "alice", "s")
        self.assertEqual([row["type"] for row in self.rows()], ["human"])
        self.assertEqual(self.rows()[0]["content"], "用户原话")

    # 验证流式回答使用同一上下文且先持久化再发送完成事件。
    async def test_stream_persisted_before_done_and_uses_same_context(self):
        await self.seed(4, session="normal")
        await self.seed(4, session="stream")
        await subject.chat_with_agent("第五轮", "alice", "normal")
        normal_messages = self.agent.invoke.call_args.args[0]["messages"]
        captured = []

        # 按用例预设逐步输出模型事件，避免真实模型调用。
        async def stream(inputs, **kwargs):
            captured.extend(inputs["messages"])
            yield AIMessageChunk(content="流式回答"), {}

        self.agent.astream = stream
        done_seen = False
        async for chunk in subject.chat_with_agent_stream("第五轮", "alice", "stream"):
            if "[DONE]" in chunk:
                done_seen = True
                rows = self.rows(session="stream")
                self.assertEqual(len(rows), 10)
                self.assertEqual(rows[-1]["content"], "流式回答")
                self.assertEqual(rows[-1]["rag_trace"], self.trace)
        self.assertTrue(done_seen)
        self.assertEqual(
            [(msg.type, msg.content) for msg in captured],
            [(msg.type, msg.content) for msg in normal_messages],
        )

    # 验证底层智能体流异常时不保存残缺完整回答或发送完成标记。
    async def test_stream_error_does_not_save_partial_answer_or_done(self):
        # 在输出期间抛出异常，验证流式错误处理。
        async def broken_stream(*args, **kwargs):
            yield AIMessageChunk(content="半截回答"), {}
            raise RuntimeError("stream failed")

        self.agent.astream = broken_stream
        chunks = [chunk async for chunk in subject.chat_with_agent_stream("问题", "alice", "s")]
        self.assertTrue(any('"type": "error"' in chunk for chunk in chunks))
        self.assertFalse(any("[DONE]" in chunk for chunk in chunks))
        self.assertEqual([row["type"] for row in self.rows()], ["human"])

    # 验证直接关闭底层智能体流会结束工作任务并保留用户消息。
    async def test_stream_close_cancels_worker_and_keeps_user(self):
        stopped = asyncio.Event()

        # 保持模型流等待，验证关闭时能够取消后台任务。
        async def waiting_stream(*args, **kwargs):
            try:
                yield AIMessageChunk(content="开始回答"), {}
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.agent.astream = waiting_stream
        stream = subject.chat_with_agent_stream("问题", "alice", "s")
        await anext(stream)
        await stream.aclose()
        self.assertTrue(stopped.is_set())
        self.assertEqual([row["type"] for row in self.rows()], ["human"])

    # 验证合成摘要不能写入原始聊天消息表。
    async def test_synthetic_summary_cannot_be_appended_as_raw_message(self):
        with self.assertRaisesRegex(ValueError, "human 或 ai"):
            await subject.storage.append_message("alice", "s", SystemMessage(content="摘要"))
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    unittest.main()
