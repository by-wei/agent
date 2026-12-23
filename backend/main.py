"""组装 FastAPI 应用，管理资源生命周期、异常处理、中间件和业务路由。"""

from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from backend.agents import close_agents
from backend.common.middleware import install_response_headers_middleware
from backend.common.uploads import UploadSizeLimitMiddleware
from backend.core.config import PROJECT_ROOT, get_settings
from backend.core.exceptions import install_exception_handlers
from backend.core.logging import configure_logging
from backend.infra.cache import cache
from backend.infra.database import close_database, init_db
from backend.modules.auth.middleware import (
    AuthGuardMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
)
from backend.modules.auth.router import router as auth_router
from backend.modules.chat.router import router as chat_router
from backend.modules.chat.runs import ChatRuns
from backend.modules.documents.router import router as documents_router
from backend.modules.health.router import router as health_router
from backend.modules.knowledge.router import router as knowledge_router
from backend.rag import close_rag

FRONTEND_DIR = PROJECT_ROOT / "frontend"


# 集中注册各业务模块路由并返回总路由器。
def build_api_router() -> APIRouter:
    api_router = APIRouter()
    api_router.include_router(auth_router)
    api_router.include_router(chat_router)
    api_router.include_router(documents_router)
    api_router.include_router(health_router)
    api_router.include_router(knowledge_router)
    return api_router


# 组装应用、中间件和静态页面，并绑定统一资源生命周期。
def create_app() -> FastAPI:
    settings = get_settings()

    # 校验启动配置、恢复遗留任务，并在退出时按顺序释放已登记资源。
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.validate_startup()
        configure_logging(settings.log_level)
        async with AsyncExitStack() as resources:
            resources.push_async_callback(close_database)
            resources.callback(cache.close)
            resources.callback(close_rag)
            resources.push_async_callback(close_agents)
            resources.push_async_callback(app.state.chat_runs.close)
            if settings.database_auto_create:
                await init_db()
            if settings.index_worker_required:
                from backend.modules.documents.bootstrap import import_legacy_corpus

                await import_legacy_corpus()
            await app.state.chat_runs.interrupt_orphans()
            yield

    app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.chat_runs = ChatRuns()
    install_exception_handlers(app)
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(AuthGuardMiddleware)
    app.add_middleware(
        UploadSizeLimitMiddleware, max_body_bytes=settings.max_upload_bytes + 1024 * 1024
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID"],
    )
    app.add_middleware(SecurityHeadersMiddleware)
    install_response_headers_middleware(app)

    app.include_router(build_api_router())
    if FRONTEND_DIR.exists():
        app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="static")
    return app


app = create_app()


# 按集中配置启动 Uvicorn 服务。
def main() -> None:
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "backend.main:app",
        host=settings.app_host,
        port=settings.app_port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
