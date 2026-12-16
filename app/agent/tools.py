"""工具集：联网搜索、本地知识库检索、综合分折算与检索计划辅助。

设计取舍：这里的函数是**被节点直接调用的普通函数**，不走 LLM function-calling。
这样链路更可预测、可测试，也更容易做超时与降级。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlparse

import httpx

from .config import AppConfig
from .rag import RAGSystem, get_rag_system

logger = logging.getLogger("art_mentor.tools")

BOCHA_SEARCH_URL = "https://api.bocha.cn/v1/web-search"


# --------------------------------------------------------------------------- #
# 联网搜索
# --------------------------------------------------------------------------- #
def _clean_text(value: Any, limit: int = 400) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _domain_of(url: str) -> str:
    try:
        return urlparse(url).netloc or ""
    except ValueError:
        return ""


def bocha_search(query: str, *, api_key: str, count: int = 6, timeout: float = 30.0) -> List[Dict[str, Any]]:
    """调用博查（Bocha）Web Search API。

    返回统一结构：[{title, url, snippet, domain, published_at, provider}]
    失败时返回空列表，并把原因写入日志（不抛异常，避免打断整条链路）。
    """
    query = (query or "").strip()
    if not query:
        return []
    if not api_key:
        logger.warning("未配置 BOCHA_API_KEY，联网检索跳过：%s", query)
        return []

    payload = {
        "query": query,
        "summary": True,
        "freshness": "noLimit",
        "count": max(1, min(int(count), 20)),
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        with httpx.Client(timeout=timeout) as client:
            response = client.post(BOCHA_SEARCH_URL, headers=headers, json=payload)
    except Exception as exc:  # noqa: BLE001
        logger.warning("联网检索请求失败 query=%r：%s: %s", query, type(exc).__name__, exc)
        return []

    if response.status_code != 200:
        logger.warning("联网检索返回异常 query=%r HTTP %s: %s", query, response.status_code, response.text[:200])
        return []

    try:
        data = response.json().get("data") or {}
        pages = data.get("webPages") or {}
        values = pages.get("value") or pages.get("items") or (pages if isinstance(pages, list) else [])
    except (ValueError, AttributeError) as exc:
        logger.warning("联网检索响应解析失败：%s", exc)
        return []

    records: List[Dict[str, Any]] = []
    for item in values or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        records.append(
            {
                "title": _clean_text(item.get("name") or item.get("title"), 120) or url,
                "url": url,
                "snippet": _clean_text(item.get("summary") or item.get("snippet"), 600),
                "domain": _domain_of(url),
                "published_at": str(item.get("datePublished") or item.get("dateLastCrawled") or ""),
                "provider": "bocha",
            }
        )
    logger.info("联网检索完成 query=%r 命中=%s", query, len(records))
    return records


def web_search(
    query: str, config: AppConfig, *, count: Optional[int] = None
) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """带统计与降级的联网检索。返回 (records, stats)。"""
    started = datetime.now()
    provider = (config.web_search_provider or "bocha").lower()
    if provider == "offline":
        return [], {
            "provider": "offline",
            "ok": False,
            "hits": 0,
            "error": "已配置为离线模式（WEB_SEARCH_PROVIDER=offline）",
        }
    records = bocha_search(
        query,
        api_key=config.bocha_api_key,
        count=count or config.web_search_count,
        timeout=float(config.llm_timeout),
    )
    stats = {
        "provider": provider,
        "ok": bool(records),
        "hits": len(records),
        "elapsed_ms": int((datetime.now() - started).total_seconds() * 1000),
        "error": "" if records else "未取得结果（额度、网络或关键词问题）",
    }
    return records, stats


# --------------------------------------------------------------------------- #
# 本地知识库
# --------------------------------------------------------------------------- #
def knowledge_base_search(
    query: str,
    config: AppConfig,
    *,
    limit: Optional[int] = None,
    year: Optional[int] = None,
    batch: Optional[str] = None,
    province: Optional[str] = None,
    category: Optional[str] = None,
    rag: Optional[RAGSystem] = None,
) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """本地知识库检索。返回 (records, stats)。

    `year` / `batch` / `province` / `category` 为元数据过滤：
    用于保证考试院数据按年隔离（主年不被参考年混入）与多省份隔离。
    """
    started = datetime.now()
    system = rag or get_rag_system(config)
    if system is None:
        return [], {"ok": False, "hits": 0, "error": "RAG 未初始化"}
    records = system.search(
        query, limit or config.rag_top_k,
        year=year, batch=batch, province=province, category=category,
    )
    stats = {
        "backend": system.backend,
        "ok": bool(records),
        "hits": len(records),
        "elapsed_ms": int((datetime.now() - started).total_seconds() * 1000),
        "error": "" if records else "知识库未命中（可能尚未灌库）",
    }
    return records, stats


# --------------------------------------------------------------------------- #
# 综合分折算（艺考核心计算口径）
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# 综合分折算（艺考核心计算口径）
# --------------------------------------------------------------------------- #
# 常见省份/类型的综合分公式（演示口径，真实以各省当年文件为准）
COMPREHENSIVE_RULES: Dict[str, Dict[str, Any]] = {
    "culture_dominant": {"label": "文化课为主（文化 50% + 专业 50% → 折算为百分制）", "culture": 0.5, "province": 0.5},
    "province_60_40": {"label": "专业 60% + 文化 40%", "culture": 0.4, "province": 0.6},
    "province_70_30": {"label": "专业 70% + 文化 30%", "culture": 0.3, "province": 0.7},
    "culture_plus_province": {"label": "文化分 + 专业分直接相加（等权）", "culture": 1.0, "province": 1.0},
}

#: 各省官方综合分公式（已核实的省份）。
#: 湖南（2026 艺术类招生实施办法 第 23 条）：
#   音乐/舞蹈/表(导)演/美术与设计/书法/戏曲(专科)：综合成绩 = 文化×30% + 专业统考×70%
#   播音与主持类：综合成绩 = 文化成绩 + 专业统考成绩
#: 注意：湖南的专业统考成绩用**原始分**（满分 300），不做 750 折算。
PROVINCE_FORMULAS: Dict[str, Dict[str, Any]] = {
    "湖南": {
        "default": {"culture": 0.30, "province": 0.70, "label": "综合成绩 = 文化成绩×30% + 专业统考成绩×70%"},
        "播音与主持类": {"culture": 1.0, "province": 1.0, "label": "综合成绩 = 文化成绩 + 专业统考成绩"},
        "decimals": 1,
        "note": "湖南 2026：专业统考成绩为原始分（满分300），不做750折算",
    },
}


def estimate_comprehensive_score(
    culture_score: float,
    province_score: float,
    *,
    rule: str = "culture_dominant",
    province: Optional[str] = None,
    category: Optional[str] = None,
    culture_full: float = 750.0,
    province_full: float = 300.0,
) -> Dict[str, Any]:
    """按给定口径估算综合分。

    两种模式：
      * 传 `province`：用该省官方公式（如湖南 = 文化×30% + 专业×70%，原始分，保留 1 位小数）；
      * 不传 `province`：用通用估算规则（百分制）。
    所有返回值都带上 `formula` 与 `disclaimer`，提示以官方文件为准。
    """
    if province and province in PROVINCE_FORMULAS:
        spec = PROVINCE_FORMULAS[province]
        cat_rule = spec.get(category or "") or spec["default"]
        score = culture_score * cat_rule["culture"] + province_score * cat_rule["province"]
        decimals = int(spec.get("decimals", 1))
        return {
            "rule": f"province:{province}:{category or 'default'}",
            "label": cat_rule["label"],
            "formula": cat_rule["label"],
            "comprehensive_score": round(score, decimals),
            "culture_score": culture_score,
            "province_score": province_score,
            "province": province,
            "category": category,
            "decimals": decimals,
            "note": spec.get("note", ""),
            "disclaimer": "按生源省当年艺术类招生工作实施办法计算；具体以官方文件为准。",
        }
    spec = COMPREHENSIVE_RULES.get(rule) or COMPREHENSIVE_RULES["culture_dominant"]
    culture_ratio = culture_score / culture_full if culture_full else 0.0
    province_ratio = province_score / province_full if province_full else 0.0
    if rule in {"culture_plus_province"}:
        score = culture_score * spec["culture"] + province_score * spec["province"]
        formula = "文化分×1 + 专业分×1"
    else:
        score = (culture_ratio * spec["culture"] + province_ratio * spec["province"]) * 100
        formula = f"文化课(百分制)×{spec['culture']} + 专业(百分制)×{spec['province']}"
    return {
        "rule": rule,
        "label": spec["label"],
        "formula": formula,
        "comprehensive_score": round(score, 2),
        "culture_score": culture_score,
        "province_score": province_score,
        "disclaimer": "折算口径为通用估算，具体公式请以生源省当年艺术类招生工作实施办法为准。",
    }


# --------------------------------------------------------------------------- #
# 检索计划辅助
# --------------------------------------------------------------------------- #
def default_search_plan(profile: Dict[str, Any], query: str, *, year: Optional[int] = None) -> List[Dict[str, Any]]:
    """模型不可用（或返回空计划）时，用规则生成一份兜底检索计划。"""
    year = year or datetime.now().year
    province = str(profile.get("province") or "").strip()
    category = str(profile.get("category") or "").strip()
    majors: Sequence[str] = profile.get("preferred_majors") or []
    colleges: Sequence[str] = profile.get("preferred_colleges") or []
    subject = " ".join([part for part in [province, category] if part]) or "艺术类"

    plan: List[Dict[str, Any]] = [
        {"channel": "local", "query": "艺术类 平行志愿 投档规则 批次", "reason": "确认批次与投档框架"},
        {"channel": "local", "query": "综合分折算 位次法 线差法", "reason": "确认分数折算口径"},
        {"channel": "local", "query": "冲稳保 梯度 设置方法", "reason": "确定梯度比例"},
    ]
    if colleges:
        plan.append({"channel": "web", "query": f"{colleges[0]} {year} 艺术类 招生简章 录取分数", "reason": "目标院校最新招生信息"})
    elif majors:
        plan.append({"channel": "web", "query": f"{subject} {majors[0]} {year} 录取分数线", "reason": "目标专业最新分数"} )
    else:
        plan.append({"channel": "web", "query": f"{subject} {year} 录取分数线 一分一段", "reason": "获取最新分数与位次"})
    if province:
        plan.append({"channel": "web", "query": f"{province} {year} 艺术类 志愿填报 政策变化", "reason": "核查当年政策调整"})
    # 去重并保留意图查询
    deduped: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for item in plan:
        key = str(item["query"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped[:5]


__all__ = [
    "bocha_search",
    "web_search",
    "knowledge_base_search",
    "estimate_comprehensive_score",
    "default_search_plan",
    "COMPREHENSIVE_RULES",
    "BOCHA_SEARCH_URL",
    "get_rag_system",
]
