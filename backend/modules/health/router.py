"""定义服务健康检查的 HTTP 路由，完成依赖注入并调用服务层。"""

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from backend.modules.health.service import check_readiness

router = APIRouter(prefix="/health", tags=["health"])


# 返回进程存活状态，不打开数据库或模型连接。
@router.get("/live")
async def liveness():
    return {"status": "ok"}


# 检查必要依赖，将检查结果映射为就绪响应状态。
@router.get("/ready")
async def readiness():
    status_code, payload = await check_readiness()
    return JSONResponse(status_code=status_code, content=payload)
