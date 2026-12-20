"""对话路由：SSE 流式、一次性执行、历史、重置。"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncIterator, Dict

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.backend.auth import device_user_id
from app.backend.schemas import (
    ChatRequest,
    ChatResponse,
    HistoryResponse,
    ProfileResponse,
    ResetRequest,
    ResetResponse,
)
from app.backend.service import get_chat_service

logger = logging.getLogger("art_mentor.router.chat")

router = APIRouter(prefix="/api/v1/chat", tags=["chat"])

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _to_response(result: Dict[str, Any]) -> ChatResponse:
    """按响应模型白名单裁剪字段，避免把内部状态泄漏给客户端。"""
    allowed = set(ChatResponse.model_fields)
    return ChatResponse(**{key: value for key, value in result.items() if key in allowed})


@router.post("/stream", summary="流式对话（SSE）")
async def stream(request: ChatRequest, http_request: Request) -> StreamingResponse:
    """以 SSE 逐事件下发执行过程。

    事件类型：status / route / phase / profile / sources / recommendation / final / error / done
    每条事件的格式为 `data: {json}\\n\\n`。
    """
    request.user_id = device_user_id(http_request, request.user_id)
    service = get_chat_service()

    async def event_stream() -> AsyncIterator[str]:
        try:
            async for event in service.stream_events(request):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except asyncio.CancelledError:  # 客户端断开
            logger.info("客户端断开，已通知工作线程收尾 thread_id=%s", request.thread_id)
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("流式对话异常")
            payload = {"type": "error", "message": f"{type(exc).__name__}: {exc}"}
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/run", response_model=ChatResponse, summary="一次性对话（非流式）")
async def run(request: ChatRequest, http_request: Request) -> ChatResponse:
    request.user_id = device_user_id(http_request, request.user_id)
    service = get_chat_service()
    try:
        result = await asyncio.to_thread(service.run, request)
    except Exception as exc:  # noqa: BLE001
        logger.exception("对话执行失败")
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
    return _to_response(result)


@router.get("/history", response_model=HistoryResponse, summary="获取会话历史")
async def history(
    http_request: Request,
    thread_id: str = Query(min_length=1, max_length=64),
    user_id: str = Query(default="default_user", min_length=1, max_length=64),
    tenant_id: str = Query(default="default_tenant", min_length=1, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
) -> HistoryResponse:
    service = get_chat_service()
    effective_user = device_user_id(http_request, user_id)
    result = await asyncio.to_thread(
        service.history,
        thread_id=thread_id,
        user_id=effective_user,
        tenant_id=tenant_id,
        limit=limit,
    )
    return HistoryResponse(**result)


@router.post("/reset", response_model=ResetResponse, summary="清空指定会话")
async def reset(request: ResetRequest, http_request: Request) -> ResetResponse:
    request.user_id = device_user_id(http_request, request.user_id)
    service = get_chat_service()
    cleared = await asyncio.to_thread(
        service.reset,
        thread_id=request.thread_id,
        user_id=request.user_id,
        tenant_id=request.tenant_id,
    )
    return ResetResponse(thread_id=request.thread_id, cleared=bool(cleared))


@router.get("/profile", response_model=ProfileResponse, summary="获取考生画像")
async def profile(
    http_request: Request,
    user_id: str = Query(default="default_user", min_length=1, max_length=64),
    tenant_id: str = Query(default="default_tenant", min_length=1, max_length=64),
) -> ProfileResponse:
    service = get_chat_service()
    effective_user = device_user_id(http_request, user_id)
    data = await asyncio.to_thread(
        service.profile, user_id=effective_user, tenant_id=tenant_id
    )
    return ProfileResponse(user_id=effective_user, profile=data or {})


__all__ = ["router"]
