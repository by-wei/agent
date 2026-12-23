"""持久化独立于浏览器连接的生成任务与回答快照，支持续传、取消和重启恢复。"""

import asyncio
import json
import time
from contextlib import suppress
from uuid import uuid4

from sqlalchemy import select

from backend.common.time import utc_iso, utc_now
from backend.core.exceptions import public_error
from backend.core.logging import get_logger
from backend.infra.cache import cache
from backend.infra.database import AsyncSessionLocal
from backend.modules.auth.models import User
from backend.modules.chat.exceptions import (
    ChatAuthInvalidError,
    ChatRunConflictError,
    ChatRunNotFoundError,
    ChatServiceUnavailableError,
)
from backend.modules.chat.models import ChatMessage, ChatRun, ChatSession
from backend.modules.chat.repository import ConversationStorage

logger = get_logger(__name__)
# 生成任务的终态集合，订阅检测到终态后发送完成事件并退出。
TERMINAL = {"completed", "cancelled", "failed", "interrupted"}


async def prepare_messages(username, session_id, message_id, text):
    from backend.agents.orchestrator import prepare_saved_chat_messages

    # ChatRun 已保存用户消息，这里只构建上下文，避免重复保存。
    return await prepare_saved_chat_messages(
        user_text=text,
        user_name=username,
        session_id=session_id,
        current_message_id=message_id,
    )


class RunStopped(Exception):
    pass


class ChatRuns:
    # 注入存储与上下文构造依赖，登记本进程持有的生成任务。
    def __init__(self, factory=AsyncSessionLocal, prepare=prepare_messages):
        self.factory = factory
        self.prepare = prepare
        # 标识本次进程实例，阻止重启前的任务继续写入。
        self.owner = uuid4().hex
        # 本进程的后台任务句柄；浏览器订阅不拥有这些任务。
        self.tasks = {}
        # 关闭标记，用于区分服务重启中断与用户主动取消。
        self.closing = False

    # 清理用户会话的消息与会话列表缓存。
    async def invalidate(self, username: str, session_id: str) -> None:
        await cache.adelete(ConversationStorage._messages_cache_key(username, session_id))
        await cache.adelete(ConversationStorage._sessions_cache_key(username))

    # 在事务中创建用户消息、助手占位消息与生成任务，再启动后台生成。
    async def start(self, user, request, stream, options):
        if self.closing:
            raise ChatServiceUnavailableError()
        session_id = request.session_id or "default_session"
        # 客户端幂等编号，相同编号的相同请求复用已有任务。
        request_id = request.request_id or uuid4().hex
        # 记录影响生成的用户选项，防止复用编号时悄悄更改请求。
        preferences = {
            "knowledge_base_ids": request.knowledge_base_ids,
            "web_research": request.web_research,
        }
        async with self.factory() as db, db.begin():
            user_stmt = select(User).where(User.id == user.id).with_for_update()
            principal = (await db.execute(user_stmt)).scalar_one_or_none()
            if principal is None or principal.auth_version != user.auth_version:
                raise ChatAuthInvalidError()
            # 1. 在用户锁保护下检查幂等请求，重复提交不得新增消息。
            existing_stmt = select(ChatRun).where(
                ChatRun.user_id == user.id,
                ChatRun.request_id == request_id,
            )
            existing = (await db.execute(existing_stmt)).scalar_one_or_none()
            if existing:
                session = await db.get(ChatSession, existing.session_ref_id)
                human = await db.get(ChatMessage, existing.human_message_id)
                if (
                    session.session_id != session_id
                    or human.content != request.message
                    or existing.options != preferences
                ):
                    raise ChatRunConflictError("请求编号已用于其他消息")
                return existing.id

            session_stmt = (
                select(ChatSession)
                .where(ChatSession.user_id == user.id, ChatSession.session_id == session_id)
                .with_for_update()
            )
            session = (await db.execute(session_stmt)).scalar_one_or_none()
            if session is None:
                session = ChatSession(user_id=user.id, session_id=session_id, metadata_json={})
                db.add(session)
                await db.flush()
            # 2. 同一会话只允许运行一个生成任务，避免上下文相互覆盖。
            active_stmt = select(ChatRun.id).where(
                ChatRun.session_ref_id == session.id,
                ChatRun.status == "running",
            )
            active = (await db.execute(active_stmt)).first()
            if active:
                raise ChatRunConflictError("当前会话仍在生成回答，请等待完成或先停止")
            human = ChatMessage(
                session_ref_id=session.id, message_type="human", content=request.message
            )
            db.add(human)
            await db.flush()
            assistant = ChatMessage(session_ref_id=session.id, message_type="ai", content="")
            db.add(assistant)
            await db.flush()
            run = ChatRun(
                id=uuid4().hex,
                user_id=user.id,
                session_ref_id=session.id,
                request_id=request_id,
                human_message_id=human.id,
                assistant_message_id=assistant.id,
                status="running",
                owner=self.owner,
                revision=0,
                rag_steps=[],
                options=preferences,
            )
            db.add(run)
            session.updated_at = utc_now()
            run_id, human_id = run.id, human.id
        task = asyncio.create_task(
            self.drive(
                run_id, user.username, session_id, human_id, request.message, stream, options
            )
        )
        self.tasks[run_id] = task
        task.add_done_callback(lambda _: self.tasks.pop(run_id, None))
        return run_id

    # 验证任务所有权与运行状态，原子保存回答快照并递增修订号。
    async def save(self, run_id, username, session_id, state):
        async with self.factory() as db, db.begin():
            run_stmt = select(ChatRun).where(ChatRun.id == run_id).with_for_update()
            run = (await db.execute(run_stmt)).scalar_one_or_none()
            if run is None or run.owner != self.owner or run.status != "running":
                raise RunStopped()
            message = await db.get(ChatMessage, run.assistant_message_id)
            message.content = state["content"]
            message.rag_trace = state["rag_trace"]
            run.rag_steps = list(state["rag_steps"])
            run.status = state["status"]
            run.error = state["error"]
            run.revision += 1
            session = await db.get(ChatSession, run.session_ref_id)
            session.updated_at = utc_now()
        await self.invalidate(username, session_id)

    # 消费智能体事件、定期持久化增量状态，并统一处理完成、停止和失败。
    async def drive(self, run_id, username, session_id, human_id, text, stream, options):
        # 本次生成的累计快照；订阅者读取持久化版本，而非直接读取模型流。
        state = {
            "content": "",
            "rag_trace": None,
            "rag_steps": [],
            "status": "running",
            "error": None,
        }
        producer = None
        try:
            await self.invalidate(username, session_id)
            messages = await self.prepare(username, session_id, human_id, text)
            # 有界队列连接模型生产与快照消费，限制尚未处理的事件积压。
            queue = asyncio.Queue(maxsize=128)

            # 把智能体事件写入有界队列，同时转发异常并发送结束标记。
            async def produce():
                try:
                    async for chunk in stream(
                        text,
                        username,
                        session_id,
                        **options,
                        prepared_messages=messages,
                        persist_reply=False,
                    ):
                        await queue.put(chunk)
                except Exception as exc:
                    await queue.put(exc)
                finally:
                    with suppress(asyncio.QueueFull):
                        queue.put_nowait(None)

            producer = asyncio.create_task(produce())
            buffer, dirty, finished = "", False, False
            # 按单调时间限制快照写入频率，不受系统时间调整影响。
            last_save = time.monotonic()
            while not finished:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=0.2)
                except TimeoutError:
                    item = ""
                    if producer.done() and queue.empty():
                        break
                if item is None:
                    break
                if isinstance(item, Exception):
                    raise item
                buffer += item
                while "\n\n" in buffer:
                    raw, buffer = buffer.split("\n\n", 1)
                    if not raw.startswith("data: "):
                        continue
                    if raw[6:] == "[DONE]":
                        finished = True
                        break
                    event = json.loads(raw[6:])
                    kind = event.get("type")
                    if kind == "content":
                        state["content"] += event["content"]
                    elif kind == "rag_step":
                        state["rag_steps"].append(event["step"])
                    elif kind == "trace":
                        state["rag_trace"] = event["rag_trace"]
                    elif kind == "error":
                        state["status"], state["error"] = "failed", event["content"]
                    dirty = True
                if dirty and time.monotonic() - last_save >= 0.2:
                    await self.save(run_id, username, session_id, state)
                    dirty, last_save = False, time.monotonic()
            if state["status"] == "running":
                state["status"] = "completed" if finished else "failed"
                state["error"] = None if finished else "生成连接意外结束，已保留收到的内容"
        except asyncio.CancelledError:
            state["status"] = "interrupted" if self.closing else "cancelled"
            state["error"] = "服务重启，已保留生成内容" if self.closing else "已停止生成"
        except RunStopped:
            return
        except Exception as exc:
            logger.exception("Chat generation failed run=%s", run_id)
            state["status"], state["error"] = "failed", public_error(exc)[1]
        finally:
            if producer is not None:
                producer.cancel()
                with suppress(asyncio.CancelledError):
                    await producer
        if not state["content"] and state["status"] != "completed":
            state["content"] = "（" + (state["error"] or "回答未完成，请重试") + "）"
        try:
            await self.save(run_id, username, session_id, state)
        except RunStopped:
            pass

    # 按用户权限读取任务及助手消息，返回可恢复的完整回答快照。
    async def snapshot(self, user_id, run_id):
        async with self.factory() as db:
            stmt = (
                select(ChatRun, ChatMessage, ChatSession.session_id)
                .join(ChatMessage, ChatMessage.id == ChatRun.assistant_message_id)
                .join(ChatSession, ChatSession.id == ChatRun.session_ref_id)
                .where(ChatRun.id == run_id, ChatRun.user_id == user_id)
            )
            result = (await db.execute(stmt)).one_or_none()
            if result is None:
                raise ChatRunNotFoundError()
            run, message, session_id = result
            return {
                "run_id": run.id,
                "session_id": session_id,
                "human_message_id": run.human_message_id,
                "assistant_message_id": run.assistant_message_id,
                "status": run.status,
                "revision": run.revision,
                "content": message.content,
                "rag_trace": message.rag_trace,
                "rag_steps": run.rag_steps,
                "error": run.error,
                **run.options,
            }

    # 按用户和会话读取消息，关联各回答的生成状态。
    async def session(self, user_id, session_id):
        async with self.factory() as db:
            session_stmt = select(ChatSession).where(
                ChatSession.user_id == user_id,
                ChatSession.session_id == session_id,
            )
            session = (await db.execute(session_stmt)).scalar_one_or_none()
            if session is None:
                return {"messages": [], "active_run": None}

            rows_stmt = (
                select(ChatMessage, ChatRun)
                .outerjoin(ChatRun, ChatRun.assistant_message_id == ChatMessage.id)
                .where(ChatMessage.session_ref_id == session.id)
                .order_by(ChatMessage.id)
            )
            rows = (await db.execute(rows_stmt)).all()
            messages, active = [], None
            for message, run in rows:
                item = {
                    "id": message.id,
                    "type": message.message_type,
                    "content": message.content,
                    "timestamp": utc_iso(message.timestamp),
                    "rag_trace": message.rag_trace,
                }
                if run:
                    item.update(
                        run_id=run.id,
                        generation_status=run.status,
                        generation_error=run.error,
                        rag_steps=run.rag_steps,
                    )
                    if run.status == "running":
                        active = run.id
                messages.append(item)
        return {
            "messages": messages,
            "active_run": await self.snapshot(user_id, active) if active else None,
        }

    # 按修订号订阅持久快照，浏览器断开仅结束订阅。
    async def events(self, user_id, run_id, *, resume=False):
        sent, steps, revision, trace = "", 0, -1, None
        first, ping_at = True, time.monotonic()

        # 将单个负载编码为既有服务端事件格式。
        def event(payload):
            return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"

        while True:
            state = await self.snapshot(user_id, run_id)
            if first:
                yield event(
                    {
                        "type": "run",
                        "run_id": state["run_id"],
                        "human_message_id": state["human_message_id"],
                        "assistant_message_id": state["assistant_message_id"],
                        "status": state["status"],
                    }
                )
                if resume:
                    yield event({"type": "replace", "content": state["content"]})
                    sent = state["content"]
                first = False
            if revision != state["revision"]:
                if state["content"] != sent:
                    yield event({"type": "content", "content": state["content"][len(sent) :]})
                    sent = state["content"]
                for step in state["rag_steps"][steps:]:
                    yield event({"type": "rag_step", "step": step})
                steps = len(state["rag_steps"])
                if state["rag_trace"] != trace:
                    trace = state["rag_trace"]
                    if trace:
                        yield event({"type": "trace", "rag_trace": trace})
                revision = state["revision"]
            if state["status"] in TERMINAL:
                if state["error"]:
                    yield event({"type": "error", "content": state["error"]})
                yield event({"type": "status", "status": state["status"]})
                yield "data: [DONE]\n\n"
                return
            if time.monotonic() - ping_at >= 10:
                yield ": keep-alive\n\n"
                ping_at = time.monotonic()
            await asyncio.sleep(0.2)

    # 验证任务归属并取消后台生成，保留已经收到的回答内容。
    async def cancel(self, user_id, run_id):
        state = await self.snapshot(user_id, run_id)
        task = self.tasks.get(run_id)
        if task and state["status"] == "running":
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        state = await self.snapshot(user_id, run_id)
        if state["status"] == "running":
            state.update(status="cancelled", error="已停止生成")
            if not state["content"]:
                state["content"] = "（已停止生成）"
            async with self.factory() as db:
                username = (await db.get(User, user_id)).username
            await self.save(run_id, username, state["session_id"], state)
        return await self.snapshot(user_id, run_id)

    # 停止当前用户指定会话中的运行任务。
    async def cancel_session(self, user_id, session_id):
        state = await self.session(user_id, session_id)
        if state["active_run"]:
            await self.cancel(user_id, state["active_run"]["run_id"])

    # 在启动时把遗留运行任务标记为中断，并保留已存回答。
    async def interrupt_orphans(self):
        async with self.factory() as db, db.begin():
            stmt = select(ChatRun).where(ChatRun.status == "running", ChatRun.owner != self.owner)
            rows = (await db.execute(stmt)).scalars().all()
            identities = []
            for run in rows:
                run.status = "interrupted"
                run.error = "服务重启，已保留生成内容，请重新发送以继续"
                run.revision += 1
                message = await db.get(ChatMessage, run.assistant_message_id)
                if not message.content:
                    message.content = "（" + run.error + "）"
                user = await db.get(User, run.user_id)
                session = await db.get(ChatSession, run.session_ref_id)
                identities.append((user.username, session.session_id))
        for username, session_id in identities:
            await self.invalidate(username, session_id)

    # 标记关闭状态、取消本进程任务并等待收尾保存完成。
    async def close(self):
        self.closing = True
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        if not tasks:
            return
        await asyncio.gather(*tasks, return_exceptions=True)
        async with self.factory() as db:
            stmt = select(ChatRun.id, ChatRun.user_id).where(
                ChatRun.owner == self.owner,
                ChatRun.status == "running",
            )
            remaining = (await db.execute(stmt)).all()
        for run_id, user_id in remaining:
            await self.cancel(user_id, run_id)
