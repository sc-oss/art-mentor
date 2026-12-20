"""元数据路由：前端下拉选项、起手问题，以及考生画像读取入口。

对外暴露两个 router：
    router         -> /api/v1/meta/options
    profile_router -> /api/v1/profile        （前端按此路径调用）
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Query, Request

from app.backend.auth import device_user_id
from app.backend.config import AppSettings
from app.backend.schemas import MetaOptionsResponse, ProfileResponse
from app.backend.service import get_chat_service

router = APIRouter(prefix="/api/v1/meta", tags=["meta"])
profile_router = APIRouter(prefix="/api/v1", tags=["profile"])
settings = AppSettings()

PROVINCES = [
    "北京", "天津", "河北", "山西", "内蒙古", "辽宁", "吉林", "黑龙江", "上海", "江苏",
    "浙江", "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南", "广东", "广西",
    "海南", "重庆", "四川", "贵州", "云南", "西藏", "陕西", "甘肃", "青海", "宁夏",
    "新疆", "香港", "澳门", "台湾",
]

EXAM_CATEGORIES = [
    "美术与设计类",
    "音乐类",
    "舞蹈类",
    "表(导)演类",
    "播音与主持类",
    "书法类",
]

STAGES = ["本科提前批", "本科批", "专科批"]

PRIORITIES = ["院校层次优先", "专业优先", "城市优先", "性价比优先", "录取概率优先"]

STARTER_PROMPTS = [
    "我是湖南美术生，统考235分、文化课480分，想学视觉传达设计，帮我推荐院校",
    "湖南美术与设计类考生，文化课420分、统考235分，怎么设置冲稳保梯度？",
    "湖南美术与设计类的综合分是怎么折算的？文化课和专业课各占多少？",
    "我是湖南美术生，想报考中国美术学院，需要什么条件？",
]


@router.get("/options", response_model=MetaOptionsResponse, summary="前端选项与起手问题")
async def options() -> MetaOptionsResponse:
    return MetaOptionsResponse(
        provinces=PROVINCES,
        exam_categories=EXAM_CATEGORIES,
        stages=STAGES,
        priorities=PRIORITIES,
        starter_prompts=STARTER_PROMPTS,
        version=settings.app_version,
    )


@profile_router.get("/profile", response_model=ProfileResponse, summary="读取考生画像")
async def profile(
    http_request: Request,
    user_id: str = Query(default="default_user", min_length=1, max_length=64),
    tenant_id: str = Query(default="default_tenant", min_length=1, max_length=64),
) -> ProfileResponse:
    """与 `GET /api/v1/chat/profile` 等价（保留两条路径以兼容不同调用方）。"""
    service = get_chat_service()
    effective_user = device_user_id(http_request, user_id)
    data = await asyncio.to_thread(
        service.profile, user_id=effective_user, tenant_id=tenant_id
    )
    return ProfileResponse(user_id=effective_user, profile=data or {})


__all__ = [
    "router",
    "profile_router",
    "PROVINCES",
    "EXAM_CATEGORIES",
    "STAGES",
    "PRIORITIES",
    "STARTER_PROMPTS",
]
