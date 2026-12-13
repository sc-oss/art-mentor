"""知识库路由：状态、检索、灌库。"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Query

from app.backend.schemas import (
    IngestRequest,
    IngestResponse,
    KnowledgeSearchResponse,
    KnowledgeStatsResponse,
)
from app.backend.service import get_chat_service

logger = logging.getLogger("art_mentor.router.knowledge")

router = APIRouter(prefix="/api/v1/knowledge", tags=["knowledge"])


@router.get("/stats", response_model=KnowledgeStatsResponse, summary="知识库状态")
async def stats() -> KnowledgeStatsResponse:
    service = get_chat_service()
    data = await asyncio.to_thread(service.knowledge_stats)
    allowed = set(KnowledgeStatsResponse.model_fields)
    return KnowledgeStatsResponse(**{key: value for key, value in data.items() if key in allowed})


@router.get("/search", response_model=KnowledgeSearchResponse, summary="检索知识库")
async def search(
    q: str = Query(min_length=1, max_length=200, description="检索词"),
    k: int = Query(default=5, ge=1, le=20),
) -> KnowledgeSearchResponse:
    service = get_chat_service()
    results = await asyncio.to_thread(service.knowledge_search, q, k)
    return KnowledgeSearchResponse(query=q, results=results)


@router.post("/ingest", response_model=IngestResponse, summary="灌入语料（本地路径）")
async def ingest(request: IngestRequest) -> IngestResponse:
    """把本地文件/目录灌入知识库。默认使用 config.json 的 rag_corpus_dir。"""
    service = get_chat_service()
    try:
        result = await asyncio.to_thread(service.ingest, request.paths, rebuild=request.rebuild)
    except Exception as exc:  # noqa: BLE001
        logger.exception("灌库失败")
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
    allowed = set(IngestResponse.model_fields)
    return IngestResponse(**{key: value for key, value in result.items() if key in allowed})


__all__ = ["router"]
