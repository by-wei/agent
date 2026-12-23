"""隔离各请求的检索范围、调用预算、追踪数据和流式步骤队列。"""

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import Any


@dataclass
class RagContext:
    # 本请求可访问的知识库与发布版本范围。
    retrieval_scope: object | None = None
    # 本请求最后一次检索的追踪结果。
    trace: dict | None = None
    # 本轮已领取的知识库工具调用次数。
    knowledge_calls: int = 0
    # 向当前浏览器订阅转发检索步骤的队列。
    queue: Any = None
    # 队列所属事件循环，供同步工具在线程间安全投递。
    loop: asyncio.AbstractEventLoop | None = None
    # 保护并行工具对单次检索预算的竞争。
    _call_lock: Lock = field(default_factory=Lock)

    # 原子占用本轮知识库调用名额，阻止并行工具重复检索。
    def claim_knowledge_call(self) -> bool:
        with self._call_lock:
            if self.knowledge_calls:
                return False
            self.knowledge_calls += 1
            return True


# 仅隔离不同请求；同请求子任务与工作线程共享其中的可变状态对象。
_context: ContextVar[RagContext | None] = ContextVar("rag_context", default=None)


# 取得当前请求的检索状态，首次访问时建立独立状态对象。
def current_context() -> RagContext:
    state = _context.get()
    if state is None:
        state = RagContext()
        _context.set(state)
    return state


# 为新一轮请求重置调用计数，并绑定本轮授权检索范围。
def reset_tool_call_guards(retrieval_scope=None) -> None:
    # 同一请求主动共享可变状态，子任务和工作线程均可记录本轮追踪。
    _context.set(RagContext(retrieval_scope=retrieval_scope))


# 在当前请求中保存最后一次检索追踪信息。
def set_last_rag_context(context: dict) -> None:
    current_context().trace = context


# 读取本请求追踪信息，并按参数决定是否清空已读值。
def get_last_rag_context(clear: bool = True) -> dict | None:
    state = current_context()
    value = state.trace
    if clear:
        state.trace = None
    return value


# 绑定检索步骤队列及所属事件循环，供同步工具安全推送。
def set_rag_step_queue(queue) -> None:
    state = current_context()
    state.queue = queue
    state.loop = asyncio.get_running_loop() if queue is not None else None


# 将检索进度线程安全地投递到本请求的流式队列。
def emit_rag_step(icon: str, label: str, detail: str = "") -> None:
    state = current_context()
    queue, loop = state.queue, state.loop
    if queue is not None and loop is not None and not loop.is_closed():
        try:
            loop.call_soon_threadsafe(
                queue.put_nowait, {"icon": icon, "label": label, "detail": detail}
            )
        except RuntimeError:
            # 同步工具结束时请求可能已经断开，此时忽略无法投递的步骤。
            return
