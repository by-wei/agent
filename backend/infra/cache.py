# 文件用途：封装 Redis 连接、键前缀、结构化缓存和排序索引，提供异步包装。

import asyncio
import json
from typing import Any

import redis

from backend.core.config import get_settings


class RedisCache:
    # 保存缓存配置并预留按需创建的 Redis 客户端。
    def __init__(self):
        self.redis_url = get_settings().redis_url.get_secret_value()
        self.key_prefix = get_settings().redis_key_prefix
        self.default_expire = get_settings().redis_cache_ttl_seconds
        self._client = None

    # 首次使用时建立 Redis 客户端，后续调用复用连接。
    def _get_client(self):
        if self._client is None:
            self._client = redis.Redis.from_url(
                self.redis_url,
                decode_responses=True,
                socket_timeout=get_settings().redis_timeout_seconds,
                socket_connect_timeout=get_settings().redis_timeout_seconds,
            )
        return self._client

    # 关闭已创建的 Redis 客户端并清空引用。
    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    # 在线程中读取结构化缓存，避免同步 Redis 调用阻塞事件循环。
    async def aget_json(self, key: str):
        return await asyncio.to_thread(self.get_json, key)

    # 在线程中写入结构化缓存，并传递可选过期时间。
    async def aset_json(self, key: str, value, expire: int | None = None) -> None:
        await asyncio.to_thread(self.set_json, key, value, expire)

    # 在线程中删除缓存键，供异步业务调用。
    async def adelete(self, key: str) -> None:
        await asyncio.to_thread(self.delete, key)

    # 为业务键补充统一前缀，隔离不同应用的数据。
    def _key(self, key: str) -> str:
        return f"{self.key_prefix}:{key}"

    # 读取缓存并解析为结构化数据，未命中时返回空值。
    def get_json(self, key: str) -> Any | None:
        try:
            value = self._get_client().get(self._key(key))
            if not value:
                return None
            # loads将json格式（形式上是str），转化为字典或者列表
            return json.loads(value)
        except Exception:
            return None

    def set_sorted_index(self, cls: str, mapping: dict | None) -> None:
        """设置排序索引"""
        try:
            if not mapping:
                return None
            index = f"{self.key_prefix}:{cls}"
            self._get_client().zadd(index, mapping)
        except Exception:
            return None

    def set_index_expire(self, cls: str, expire_time: int) -> None:
        """为索引设置过期时间"""
        try:
            index = f"{self.key_prefix}:{cls}"
            self._get_client().expire(index, time=expire_time or self.default_expire)
        except Exception:
            return None

    def get_latest_data(self, cls: str, limit: int = 10) -> list[str]:
        """按索引降序获取最新数据"""
        try:
            index = f"{self.key_prefix}:{cls}"
            datas = self._get_client().zrevrange(index, 0, limit - 1)
            return datas or []
        except Exception:
            return []

    # 序列化数据后写入 Redis，并设置可选的过期时间。
    def set_json(self, key: str, value: Any, expire: int | None = None) -> None:
        try:
            # 转化为json字符串格式
            payload = json.dumps(value, ensure_ascii=False)
            self._get_client().set(self._key(key), payload, ex=(expire or self.default_expire))
        except Exception:
            return

    def delete(self, key: str) -> None:
        """删除单个键"""
        try:
            self._get_client().delete(self._key(key))
        except Exception:
            return

    def delete_pattern(self, pattern: str) -> None:
        """根据模式匹配删除---可以理解为模糊删除"""
        try:
            full_pattern = self._key(pattern)  # 未启用的示例代码："supermew:user:*"
            keys = list(
                self._get_client().scan_iter(match=full_pattern, count=200)
            )  # 返回一个列表 如['supermew:user:1', 'supermew:user:2', 'supermew:user:3']
            if keys:
                self._get_client().delete(*keys)  # 对列表进行解包操作，逐一删除
        except Exception:
            return


cache = RedisCache()
