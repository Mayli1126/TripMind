"""FastAPI主应用"""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from ..config import get_settings, validate_config, print_config
from .routes import trip, poi, library, map as map_routes, guide, planner_chat
from ..services.planning_job_service import planning_job_service
from ..services.auth_service import auth_service
from .auth import AuthMiddleware
from .routes import auth
from .routes import conversations
from .routes import plaza
from .routes import admin_llm
from .routes import share
from ..services.runtime_service import runtime_status, warmup_planning_runtime
from ..infrastructure.applog import get_logger

logger = get_logger(__name__)

# 获取配置
settings = get_settings()

# 生命周期：startup 体在 yield 前、shutdown 体在 yield 后；调用顺序与异常语义与原 @app.on_event 完全一致。
@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用启动/关闭生命周期（替代已废弃的 @app.on_event）。"""
    auth_service.initialize()
    from ..services.job_submission_service import initialize as initialize_submissions
    initialize_submissions()
    from ..services.conversation_store import initialize
    initialize()
    from ..services.memory_store import initialize as initialize_memory
    initialize_memory()
    from ..services.advisory_refresh_service import initialize as initialize_advisories
    initialize_advisories()
    if not auth_service.has_admin():
        logger.warning("账号系统已启用，请先运行 python -m app.services.auth_service create-admin --username admin 创建管理员。")
    logger.info("\n" + "="*60)
    logger.info(f"{settings.app_name} v{settings.app_version}")
    logger.info("="*60)

    # 打印配置信息
    print_config()

    # 验证配置
    try:
        validate_config()
        logger.info("\n配置验证通过")
    except ValueError as e:
        logger.error(f"\n配置验证失败:\n{e}")
        logger.error("\n请检查.env文件并确保所有必要的配置项都已设置")
        raise

    logger.info("\n" + "="*60)
    logger.info("API文档: http://localhost:8000/docs")
    logger.info("ReDoc文档: http://localhost:8000/redoc")
    logger.info("="*60 + "\n")

    maps_ready = True
    if settings.mcp_warmup_on_startup:
        logger.info("正在离线预热地图工具；HTTP 进程启动不等于地图工具已就绪。")
        try:
            await run_in_threadpool(warmup_planning_runtime)
        except Exception:
            maps_ready = False
            logger.warning("地图预热未完成：账号和历史行程仍可访问，暂不启动规划 Worker。")
    # 启动准备完成后再启动任务执行器，避免排队任务与工具安装争抢资源。
    if settings.redis_enabled and maps_ready:
        from ..infrastructure import redis_client
        from ..services.planning_worker import start_worker
        if redis_client.redis_available():
            start_worker()
        else:
            logger.warning("Redis 不可达，规划暂不可用；请恢复 Redis，或显式设置 REDIS_ENABLED=false 后重启。")

    yield

    logger.info("\n" + "="*60)
    logger.info("应用正在关闭...")
    logger.info("="*60 + "\n")
    if settings.redis_enabled:
        from ..services.planning_worker import stop_worker
        stop_worker()
    planning_job_service.shutdown()
    from ..services.job_process import isolated_executor
    isolated_executor.stop()
    from ..infrastructure.shared_cache import shared_cache
    shared_cache.close()
    from ..infrastructure.provider_guard import provider_guard
    provider_guard.close()
    from ..infrastructure.mcp_client import shutdown_amap_manager
    await run_in_threadpool(shutdown_amap_manager)


# 创建FastAPI应用
app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="TripMind 智能旅行规划 API",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

# 配置CORS
app.add_middleware(AuthMiddleware)
from .request_trace import RequestTraceMiddleware
app.add_middleware(RequestTraceMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.get_cors_origins_list(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=['X-Request-ID'],
)

# 注册路由
app.include_router(trip.router, prefix="/api")
app.include_router(poi.router, prefix="/api")
app.include_router(map_routes.router, prefix="/api")
app.include_router(library.router, prefix="/api")
app.include_router(guide.router, prefix="/api")
app.include_router(planner_chat.router, prefix="/api")
app.include_router(auth.router, prefix="/api")
app.include_router(conversations.router, prefix="/api")
app.include_router(plaza.router, prefix="/api")
app.include_router(auth.admin_router, prefix="/api")
app.include_router(admin_llm.router, prefix="/api")
# 分享页 HTML 壳不在 /api 下：爬虫要拿同源 HTML 才读得到 og 标签。
app.include_router(share.router)


@app.get("/")
async def root():
    """根路径"""
    return {
        "name": settings.app_name,
        "version": settings.app_version,
        "status": "running",
        "docs": "/docs",
        "redoc": "/redoc"
    }


@app.get("/health")
async def health():
    """健康检查"""
    return {
        "status": "healthy",
        "service": settings.app_name,
        "version": settings.app_version
    }


@app.get("/health/ready")
async def readiness():
    state = runtime_status()
    return JSONResponse({"ready": state["ready"], "maps_ready": state["mcp"]["ready"],
                         "worker_running": state["worker"]["running"]}, status_code=200 if state["ready"] else 503)


if __name__ == "__main__":
    import uvicorn
    
    uvicorn.run(
        "app.api.main:app",
        host=settings.host,
        port=settings.port,
        reload=True
    )
