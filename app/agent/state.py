"""状态定义：art-mentor 的 LangGraph 共享状态 VolunteerState。

设计说明：
  * `messages` 使用 `add_messages` reducer（按消息 ID 去重/合并），而不是裸 `operator.add`，
    避免二次执行时消息重复膨胀。
  * 所有节点写入的键都必须在 TypedDict 中声明——未声明的键会被 LangGraph 静默忽略，
    读写「幽灵字段」是极难排查的问题。
"""

from __future__ import annotations

from typing import Annotated, Any, Dict, List, Optional

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages
from typing_extensions import TypedDict


class VolunteerState(TypedDict, total=False):
    """全链路共享状态。

    total=False：节点可以只返回自己更新的键（LangGraph 的 partial update 语义）。

    注意：`web_search` 与 `local_rag` 在同一 superstep 并行执行，凡是**两个节点都会写**的键
    必须带 reducer，否则 LangGraph 会抛 `InvalidUpdateError: Can receive only one value per step`。
    这里 `retrieval_stats`（合并字典）与 `phase`（取最后一次非空写入）就是为此标注的。
    """

    # ---- 输入 ----
    query: str
    user_id: str
    tenant_id: str
    thread_id: str
    memory_context: str
    request_profile: Dict[str, Any]
    messages: Annotated[List[BaseMessage], add_messages]

    # ---- 意图路由 ----
    route: str  # volunteer | chitchat
    intent_category: str
    intent_reason: str
    intent_confidence: float
    #: 路由结论：recommend | consult | followup | clarify | chitchat
    response_mode: str
    router_confidence: float
    router_source: str
    router_signals: List[str]

    # ---- 上一轮上下文（用于代词/追问继承） ----
    previous_response_mode: str
    previous_has_recommendations: bool
    previous_recommendations: Dict[str, Any]

    # ---- 考生画像 ----
    profile: Dict[str, Any]
    profile_missing: List[str]
    follow_up_questions: List[str]

    # ---- 检索规划 ----
    plan: str
    search_plan: List[Dict[str, Any]]  # [{channel, query, reason}]

    # ---- 检索结果 ----
    web_evidence: List[Dict[str, Any]]
    local_evidence: List[Dict[str, Any]]
    evidence_pool: List[Dict[str, Any]]
    source_index: List[Dict[str, Any]]
    retrieval_stats: Annotated[Dict[str, Any], merge_dicts]
    web_search_trace: List[Dict[str, Any]]
    local_rag_trace: List[Dict[str, Any]]

    # ---- 分析与产出 ----
    fusion: str
    analysis: str
    audit_flags: List[Dict[str, Any]]
    recommendations: Dict[str, List[Dict[str, Any]]]
    recommendation_summary: str
    recommendation_source: str  # structured | llm
    eligibility: Dict[str, Any]
    needs_more: bool
    gaps: List[str]
    supplementary_queries: List[Dict[str, Any]]

    # ---- 输出 ----
    draft: str
    answer: str
    answer_markdown: str
    error: str

    # ---- 循环控制 ----
    iteration: int
    max_iterations: int
    phase: Annotated[str, last_str]


def merge_dicts(left: Optional[Dict[str, Any]], right: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """字典合并 reducer：并行节点各自提交自己的增量，互不覆盖。"""
    merged: Dict[str, Any] = dict(left or {})
    merged.update(right or {})
    return merged


def last_str(left: Optional[str], right: Optional[str]) -> str:
    """取最后一次非空写入（用于并行节点都会更新的进度标记）。"""
    return right if right else (left or "")


def create_initial_state(
    query: str,
    *,
    user_id: str,
    tenant_id: str,
    thread_id: str,
    max_iterations: int,
    memory_context: str = "",
    request_profile: Optional[Dict[str, Any]] = None,
    previous_response_mode: str = "",
    previous_has_recommendations: bool = False,
    previous_recommendations: Optional[Dict[str, Any]] = None,
) -> VolunteerState:
    """构造一张新图的完整初始状态（所有键都显式给默认值，便于调试与序列化）。"""
    return {
        "query": query,
        "user_id": user_id,
        "tenant_id": tenant_id,
        "thread_id": thread_id,
        "memory_context": memory_context,
        "request_profile": dict(request_profile or {}),
        "messages": [],
        "route": "",
        "intent_category": "",
        "intent_reason": "",
        "intent_confidence": 0.0,
        "response_mode": "consult",
        "router_confidence": 0.0,
        "router_source": "",
        "router_signals": [],
        "previous_response_mode": previous_response_mode,
        "previous_has_recommendations": previous_has_recommendations,
        "previous_recommendations": dict(previous_recommendations or {}),
        "profile": {},
        "profile_missing": [],
        "follow_up_questions": [],
        "plan": "",
        "search_plan": [],
        "web_evidence": [],
        "local_evidence": [],
        "evidence_pool": [],
        "source_index": [],
        "retrieval_stats": {},
        "web_search_trace": [],
        "local_rag_trace": [],
        "fusion": "",
        "analysis": "",
        "audit_flags": [],
        "recommendations": {"chong": [], "wen": [], "bao": []},
        "recommendation_summary": "",
        "recommendation_source": "",
        "eligibility": {},
        "needs_more": False,
        "gaps": [],
        "supplementary_queries": [],
        "draft": "",
        "answer": "",
        "answer_markdown": "",
        "error": "",
        "iteration": 0,
        "max_iterations": max_iterations,
        "phase": "initialized",
    }


def merge_unique(items: List[Dict[str, Any]], key: str = "source_id") -> List[Dict[str, Any]]:
    """按 key 去重（保留首次出现），供证据合并使用。"""
    seen: set[str] = set()
    merged: List[Dict[str, Any]] = []
    for item in items:
        marker = str(item.get(key, "")).strip()
        if not marker or marker in seen:
            continue
        seen.add(marker)
        merged.append(item)
    return merged


__all__ = [
    "VolunteerState",
    "create_initial_state",
    "merge_unique",
    "merge_dicts",
    "last_str",
]
