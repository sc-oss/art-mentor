"""知识库路由：状态、检索、上传灌库（异步任务）、文档管理。"""

from __future__ import annotations

import asyncio
import logging
from typing import List

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile

from app.backend.auth import require_admin
from app.backend.schemas import (
    IngestRequest,
    IngestResponse,
    KnowledgeDeleteResponse,
    KnowledgeDocumentsResponse,
    KnowledgeJobResponse,
    KnowledgeSearchResponse,
    KnowledgeStatsResponse,
)
from app.backend.service import get_chat_service, get_knowledge_service
from app.backend.service.knowledge_service import MAX_UPLOAD_BYTES

logger = logging.getLogger("art_mentor.router.knowledge")

router = APIRouter(
    prefix="/api/v1/knowledge",
    tags=["knowledge"],
    dependencies=[Depends(require_admin)],
)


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


# --------------------------------------------------------------------------- #
# 管理端：上传灌库（异步任务）
# --------------------------------------------------------------------------- #
@router.post(
    "/upload",
    response_model=KnowledgeJobResponse,
    status_code=202,
    summary="上传文档并灌入知识库（异步）",
)
async def upload(
    file: UploadFile = File(..., description="Markdown / 文本文件（.md / .markdown / .txt）"),
    title: str = Form(..., description="文档标题"),
    source_type: str = Form(..., description="来源类型：official / policy / material / other"),
    year: int = Form(..., description="年份（2000~2100）"),
    province: str = Form(..., description="省份；填 全国/通用 表示通用文档"),
    art_category: str = Form(..., description="科类；填 通用 表示通用文档"),
    batch: str = Form(..., description="批次；填 通用 表示通用文档"),
    doc_type: str = Form(..., description="文档类型：policy / method / data / guide / material / other"),
) -> KnowledgeJobResponse:
    """上传单个 md/txt 文件；每次上传都生成新的 doc_id（同名文件不覆盖，新建版本）。"""
    service = get_knowledge_service()
    try:
        content = await file.read(MAX_UPLOAD_BYTES + 1)
        job = await asyncio.to_thread(
            service.submit_upload,
            filename=file.filename or "upload.txt",
            content=content,
            title=title,
            source_type=source_type,
            year=year,
            province=province,
            art_category=art_category,
            batch=batch,
            doc_type=doc_type,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        await file.close()
    return KnowledgeJobResponse(**job)


@router.get("/jobs", response_model=List[KnowledgeJobResponse], summary="最近上传任务")
async def list_jobs(limit: int = Query(default=20, ge=1, le=100)) -> List[KnowledgeJobResponse]:
    service = get_knowledge_service()
    jobs = await asyncio.to_thread(service.list_jobs, limit)
    return [KnowledgeJobResponse(**job) for job in jobs]


@router.get("/jobs/{job_id}", response_model=KnowledgeJobResponse, summary="查询上传任务")
async def get_job(job_id: str) -> KnowledgeJobResponse:
    service = get_knowledge_service()
    job = await asyncio.to_thread(service.get_job, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return KnowledgeJobResponse(**job)


# --------------------------------------------------------------------------- #
# 管理端：文档管理
# --------------------------------------------------------------------------- #
@router.get("/documents", response_model=KnowledgeDocumentsResponse, summary="知识库文档列表")
async def list_documents() -> KnowledgeDocumentsResponse:
    service = get_knowledge_service()
    documents = await asyncio.to_thread(service.documents)
    return KnowledgeDocumentsResponse(documents=documents, total=len(documents))


@router.delete(
    "/documents/{doc_id}", response_model=KnowledgeDeleteResponse, summary="删除知识库文档"
)
async def delete_document(doc_id: str) -> KnowledgeDeleteResponse:
    service = get_knowledge_service()
    try:
        result = await asyncio.to_thread(service.delete_document, doc_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not result.get("found"):
        raise HTTPException(status_code=404, detail="文档不存在")
    if result.get("error"):
        raise HTTPException(status_code=502, detail=str(result["error"]))
    return KnowledgeDeleteResponse(**result)


__all__ = ["router"]
