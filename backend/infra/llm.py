"""按用途按需创建并缓存聊天模型，统一关闭底层模型连接。"""

import asyncio
from contextlib import AsyncExitStack
from functools import lru_cache
from typing import Literal

from backend.core.config import get_settings

_created_models: list = []


def init_chat_model(*args, **kwargs):
    """实际创建模型时再导入适配器，保持应用导入轻量。"""
    from langchain.chat_models import init_chat_model as create_model

    return create_model(*args, **kwargs)


# 按用途按需创建并缓存模型。
@lru_cache(maxsize=4)
def get_chat_model(
    role: Literal["answer", "summary", "router", "grader"] = "answer",
):
    settings = get_settings()

    if role == "grader":
        name = settings.grade_model
    else:
        name = settings.model

    key = settings.ark_api_key.get_secret_value()
    if not name or not key:
        raise RuntimeError(
            f"Model role '{role}' requires API_KEY (or ARK_API_KEY) and a configured model"
        )

    model = init_chat_model(
        model=name,
        model_provider="openai",
        api_key=key,
        base_url=settings.base_url or None,
        temperature=0.3 if role == "answer" else 0,
        stream_usage=True,
        timeout=settings.model_timeout_seconds,
        max_retries=settings.model_max_retries,
    )
    _created_models.append(model)
    return model


# 清空模型缓存并关闭已初始化客户端持有的网络连接。
async def close_models() -> None:
    models = list(_created_models)
    _created_models.clear()
    get_chat_model.cache_clear()
    async with AsyncExitStack() as resources:
        for model in models:
            sync_client = getattr(model, "root_client", None)
            async_client = getattr(model, "root_async_client", None)
            if sync_client is not None:
                resources.push_async_callback(asyncio.to_thread, sync_client.close)
            if async_client is not None:
                resources.push_async_callback(async_client.close)
