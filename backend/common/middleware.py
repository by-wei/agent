"""为响应添加请求标识及缓存控制头，便于排查请求与控制缓存。"""

from uuid import uuid4

from fastapi import FastAPI


# 注册统一响应头中间件。
def install_response_headers_middleware(app: FastAPI) -> None:
    # 为本次响应补充请求追踪标识与缓存策略。
    @app.middleware("http")
    async def response_headers(request, call_next):
        request.state.request_id = uuid4().hex
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        path = request.url.path
        if path.startswith("/auth/") or path == "/" or path.endswith((".html", ".js", ".css")):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return response
