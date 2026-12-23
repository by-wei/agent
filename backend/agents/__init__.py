"""声明对话编排包，统一清理已初始化的智能体和模型资源。"""

import sys


async def close_agents() -> None:
    """清空已创建的智能体缓存，并关闭已初始化的模型客户端。"""
    orchestrator = sys.modules.get("backend.agents.orchestrator")
    if orchestrator is not None:
        orchestrator.get_agent.cache_clear()
    llm = sys.modules.get("backend.infra.llm")
    if llm is not None:
        await llm.close_models()
