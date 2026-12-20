"""FastAPI 应用装配。

启动方式（推荐）：
    .venv\\Scripts\\python.exe main.py                # 项目根入口，读取 .env 的 HOST/PORT
    .venv\\Scripts\\python.exe -m uvicorn app.app_main:app --port 8000 --reload

应用装配要点：
  * 有 lifespan：退出时释放 checkpointer / Redis / Postgres 连接；
  * 所有路由统一挂在同一 app 上，CORS 白名单来自配置；
  * 额外提供 /health/deep 真实探测依赖，避免「健康检查通过但依赖全挂」的假象。
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:  # 允许 `python app/app_main.py` 直接运行
    sys.path.insert(0, str(ROOT_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT_DIR / ".env")

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

from app.backend.auth import (  # noqa: E402
    DEVICE_COOKIE,
    DEVICE_TTL_SECONDS,
    cookie_secure,
    make_device_token,
    new_device_user_id,
    normalize_device_user_id,
    verify_device_token,
)
from app.backend.config import AppSettings  # noqa: E402
from app.backend.router import (  # noqa: E402
    admin_router,
    chat_router,
    health_router,
    knowledge_router,
    meta_router,
    profile_router,
)
from app.backend.service import get_chat_service, shutdown_chat_service  # noqa: E402

logger = logging.getLogger("art_mentor.app")


def configure_logging(level: str = "INFO") -> None:
    """统一日志格式（含模块名，便于定位节点级问题）。"""
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)-28s | %(message)s",
        datefmt="%H:%M:%S",
    )
    for noisy in ("httpx", "httpcore", "urllib3", "dashscope"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """应用生命周期：启动只做轻量准备，后台预热运行时，退出时释放外部连接。"""
    settings = AppSettings()
    logger.info("%s v%s 启动（env=%s）", settings.app_name, settings.app_version, settings.app_env)
    logger.info("配置文件：%s", settings.config_path)

    def _warm_runtime() -> None:
        """后台预热：不阻塞服务启动，把首次请求的初始化开销提前到启动阶段。"""
        started = time.perf_counter()
        try:
            service = get_chat_service()
            runtime = service.runtime  # 触发 ensure_ready（RAG / 记忆 / checkpointer / 图）
            embedding_ok = None
            if runtime.rag is not None:
                try:
                    embedding_ok = bool(runtime.rag.health().get("embedding_ok"))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("runtime_warmup embedding probe failed: %s", exc)
            logger.info(
                "runtime_warmup %s",
                json.dumps(
                    {
                        "ok": True,
                        "elapsed_ms": int((time.perf_counter() - started) * 1000),
                        "embedding_ok": embedding_ok,
                    },
                    ensure_ascii=False,
                ),
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "runtime_warmup %s",
                json.dumps(
                    {
                        "ok": False,
                        "elapsed_ms": int((time.perf_counter() - started) * 1000),
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                    ensure_ascii=False,
                ),
            )

    threading.Thread(target=_warm_runtime, daemon=True, name="runtime-warmup").start()
    try:
        yield
    finally:
        logger.info("正在释放运行时资源…")
        shutdown_chat_service()
        logger.info("已退出")


def create_app() -> FastAPI:
    """构建 FastAPI 应用。"""
    settings = AppSettings()
    configure_logging(settings.log_level)

    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description=(
            "艺术生志愿填报 Agent 系统：LangGraph 编排的意图识别 → 考生画像 → 联网检索 + 本地 RAG → "
            "证据融合 → 冲稳保志愿推荐；不相关输入自动切换为普通对话。"
        ),
        lifespan=lifespan,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    secure_cookie = cookie_secure()

    @application.middleware("http")
    async def device_identity_middleware(request: Request, call_next):
        """给每个浏览器/设备签发匿名用户 Cookie，避免所有设备共用 u1。"""
        uid = verify_device_token(request.cookies.get(DEVICE_COOKIE, "")) or ""
        new_token = ""
        if not uid:
            candidate = normalize_device_user_id(request.headers.get("X-Device-Id", ""))
            uid = candidate or new_device_user_id()
            new_token = make_device_token(uid)
        request.state.device_user_id = uid
        response = await call_next(request)
        if new_token:
            response.set_cookie(
                key=DEVICE_COOKIE,
                value=new_token,
                max_age=DEVICE_TTL_SECONDS,
                httponly=True,
                samesite="lax",
                secure=secure_cookie,
                path="/",
            )
        return response

    application.include_router(health_router)
    application.include_router(admin_router)
    application.include_router(chat_router)
    application.include_router(knowledge_router)
    application.include_router(meta_router)
    application.include_router(profile_router)

    @application.get("/", include_in_schema=False)
    async def index() -> dict:
        return {
            "service": settings.app_name,
            "version": settings.app_version,
            "docs": "/docs",
            "health": "/health",
            "chat_stream": "POST /api/v1/chat/stream",
        }

    return application


app = create_app()


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    runtime_settings = AppSettings()
    uvicorn.run(
        "app.app_main:app",
        host=runtime_settings.host,
        port=runtime_settings.port,
        reload=runtime_settings.reload,
        log_level=runtime_settings.log_level.lower(),
    )
