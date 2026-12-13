"""健康检查路由。"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Query

from app.backend.config import AppSettings
from app.backend.schemas import HealthResponse
from app.backend.service import get_chat_service

router = APIRouter(tags=["health"])
settings = AppSettings()


@router.get("/health", response_model=HealthResponse, summary="轻量健康检查")
async def health() -> HealthResponse:
    """不触发重型初始化；运行时未就绪时只报未初始化。"""
    info = get_chat_service().health()
    return HealthResponse(
        status="ok",
        version=settings.app_version,
        initialized=bool(info.get("initialized")),
        dependencies=info.get("dependencies") or {},
    )


@router.get("/health/deep", response_model=HealthResponse, summary="深度健康检查（会初始化依赖）")
async def health_deep(probe_embedding: bool = Query(default=True, description="是否真实探测向量化服务")) -> HealthResponse:
    """强制初始化运行时并返回各依赖的实际状态（模型 / 搜索 / RAG / 记忆 / checkpointer）。"""
    service = get_chat_service()
    info = await asyncio.to_thread(service.health, deep=True)
    dependencies = dict(info.get("dependencies") or {})
    if not probe_embedding:
        dependencies.pop("rag", None)
    return HealthResponse(
        status="ok",
        version=settings.app_version,
        initialized=bool(info.get("initialized")),
        dependencies=dependencies,
    )


__all__ = ["router"]
