"""校验认证请求来源与大小，执行入口限流并添加浏览器安全响应头。"""

import asyncio
import hashlib
import hmac
import json
from urllib.parse import urlsplit

from fastapi.responses import JSONResponse
from jose import JWTError, jwt

from backend.core.config import get_settings
from backend.infra.cache import cache

# 需要校验浏览器来源和请求体上限的认证写入接口。
_UNSAFE_AUTH = {
    "/auth/login",
    "/auth/register",
    "/auth/refresh",
    "/auth/logout",
    "/auth/logout-all",
}
# 计数与首次设置过期时间在同一段 Redis 脚本内原子完成。
_SCRIPT = """
local n = redis.call('INCR', KEYS[1])
if n == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return {n, redis.call('TTL', KEYS[1])}
"""


# 直接发送拒绝响应，避免请求继续进入认证或业务处理。
async def reject(scope, receive, send, code, message, headers=None):
    await JSONResponse({"detail": message}, status_code=code, headers=headers)(scope, receive, send)


# 将合法网页来源转换为协议、主机和端口组合，便于精确比较。
def origin(value):
    try:
        url = urlsplit(value)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
            return None
        return (
            url.scheme,
            url.hostname.lower(),
            url.port or (443 if url.scheme == "https" else 80),
        )
    except ValueError:
        return None


class AuthGuardMiddleware:
    # 保存需要保护的下游应用。
    def __init__(self, app):
        self.app = app

    # 在认证前校验来源、请求长度、读取时限与媒体类型。
    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope["path"] not in _UNSAFE_AUTH
            or scope["method"] != "POST"
        ):
            return await self.app(scope, receive, send)
        settings = get_settings()
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        supplied = headers.get("origin") or headers.get("referer")
        own = origin(scope.get("scheme", "http") + "://" + headers.get("host", ""))
        # 当前服务来源与显式允许的跨域来源共同组成信任集合。
        allowed = {origin(x) for x in settings.cors_origins} | {own}
        if (supplied and (origin(supplied) is None or origin(supplied) not in allowed)) or (
            not supplied and headers.get("sec-fetch-site") in {"cross-site", "same-site"}
        ):
            return await reject(scope, receive, send, 403, "认证请求来源不受信任")
        try:
            declared = int(headers.get("content-length", "0"))
            if declared < 0:
                raise ValueError()
        except ValueError:
            return await reject(scope, receive, send, 400, "请求长度无效")
        if declared > settings.auth_body_limit_bytes:
            return await reject(scope, receive, send, 413, "认证请求过大")
        # 有大小和读取时限约束的请求体缓冲，稍后只向下游重放一次。
        data = bytearray()
        try:
            async with asyncio.timeout(10):
                while True:
                    event = await receive()
                    if event["type"] == "http.disconnect":
                        return
                    data.extend(event.get("body", b""))
                    if len(data) > settings.auth_body_limit_bytes:
                        return await reject(scope, receive, send, 413, "认证请求过大")
                    if not event.get("more_body"):
                        break
        except TimeoutError:
            return await reject(scope, receive, send, 408, "认证请求读取超时")
        media = headers.get("content-type", "").split(";", 1)[0].lower()
        if data or scope["path"] in {"/auth/login", "/auth/register"}:
            if media != "application/json" and not (
                media.startswith("application/") and media.endswith("+json")
            ):
                return await reject(scope, receive, send, 415, "认证请求必须使用 JSON")
        try:
            payload = json.loads(data) if data else {}
            scope["auth_username"] = (
                str(payload.get("username", "")).strip().casefold()
                if isinstance(payload, dict)
                else ""
            )
        except (ValueError, UnicodeError):
            scope["auth_username"] = ""
        delivered = False

        # 将已检查的请求体重放一次，供下游正常解析。
        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(data), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


class RateLimitMiddleware:
    # 保存需要执行入口限流的下游应用。
    def __init__(self, app):
        self.app = app

    # 按接口类别与身份维度执行分布式限流，依赖故障时拒绝绕过。
    async def __call__(self, scope, receive, send):
        settings = get_settings()
        if (
            scope["type"] != "http"
            or not settings.rate_limit_enabled
            or scope["method"] in {"GET", "HEAD", "OPTIONS"}
        ):
            return await self.app(scope, receive, send)
        path = scope["path"]
        if not path.startswith(("/auth/", "/chat", "/documents", "/knowledge-bases")):
            return await self.app(scope, receive, send)
        ip = (scope.get("client") or ("unknown",))[0]
        if path.startswith("/auth/"):
            policy = "auth"
        elif path.startswith("/chat"):
            policy = "chat"
        else:
            policy = "documents"
        limit = 30 if policy == "auth" else 60
        # 同时约束客户端地址与可识别用户，各维度独立消耗配额。
        identities = [("ip:" + ip, limit)]
        if scope.get("auth_username"):
            identities.append(("username:" + scope["auth_username"], 10))
        headers = dict(scope["headers"])
        bearer = headers.get(b"authorization", b"").decode()
        if bearer.startswith("Bearer "):
            try:
                payload = jwt.decode(
                    bearer[7:], settings.signing_key(), algorithms=[settings.jwt_algorithm]
                )
                identities.append(("user:" + str(payload.get("sub", "")), 30))
            except JWTError:
                pass
        secret = settings.rate_limit_hmac_key.get_secret_value() or settings.signing_key()
        try:
            for identity, quota in identities:
                # 用带密钥摘要构造限流键，避免将用户名或客户端地址明文写入键名。
                key = hmac.new(
                    secret.encode(), (policy + ":" + identity).encode(), hashlib.sha256
                ).hexdigest()
                count, ttl = await asyncio.to_thread(
                    cache._get_client().eval,
                    _SCRIPT,
                    1,
                    settings.redis_key_prefix + ":rate:" + key,
                    60,
                )
                if count > quota:
                    return await reject(
                        scope,
                        receive,
                        send,
                        429,
                        "请求过于频繁，请稍后再试",
                        {"Retry-After": str(max(int(ttl), 1))},
                    )
        except Exception:
            return await reject(scope, receive, send, 503, "请求限流服务暂时不可用")
        await self.app(scope, receive, send)


class SecurityHeadersMiddleware:
    # 保存需要添加浏览器安全响应头的下游应用。
    def __init__(self, app):
        self.app = app

    # 包装响应发送器，为响应起始事件补充安全头。
    async def __call__(self, scope, receive, send):
        # 在保留原事件内容的同时加入内容类型、页面嵌入与来源策略。
        async def secured(event):
            if event["type"] == "http.response.start":
                event.setdefault("headers", []).extend(
                    [
                        (b"x-content-type-options", b"nosniff"),
                        (b"x-frame-options", b"DENY"),
                        (b"referrer-policy", b"strict-origin-when-cross-origin"),
                        (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
                        (
                            b"content-security-policy",
                            b"default-src 'self'; script-src 'self' 'unsafe-eval' https://unpkg.com https://cdn.jsdelivr.net; style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com https://fonts.googleapis.com; font-src 'self' https://cdnjs.cloudflare.com https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'",
                        ),
                    ]
                )
            await send(event)

        await self.app(scope, receive, secured)
