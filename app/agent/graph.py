"""LangGraph 编排：节点、条件路由与整体执行路径。

    START
      │
    intent ──不相关──> chitchat ──> END
      │
    相关
      ▼
    profile -> plan ─┬─> web_search ─┐
                     └─> local_rag  ─┴─> fuse -> recommend ─┬─> finalize -> END
                                                           └─> reflect ─┐
                                                                        │
                                              web_search / local_rag <──┘

说明：
  * `plan` 并行扇出到 `web_search` 与 `local_rag`（同一 superstep），两者在 `fuse` 汇聚；
  * `recommend` 之后若仍有信息缺口且未达 `max_iterations`，走 `reflect` 补搜一轮；
  * 循环由 `reflect` 的 iteration+1 与 `route_after_recommend` 共同收敛。
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from langgraph.graph import END, START, StateGraph

from .nodes import VolunteerNodes
from .state import VolunteerState

logger = logging.getLogger("art_mentor.graph")


def route_after_intent(state: VolunteerState) -> str:
    """意图分流：不相关走闲聊，相关走志愿填报主链路。"""
    return "chitchat" if str(state.get("route") or "") == "chitchat" else "volunteer"


def route_after_recommend(state: VolunteerState) -> str:
    """是否还需要补一轮检索。"""
    needs_more = bool(state.get("needs_more"))
    iteration = int(state.get("iteration") or 0)
    max_iterations = int(state.get("max_iterations") or 0)
    if needs_more and iteration < max_iterations:
        logger.info("存在信息缺口，进入补搜（iteration=%s/%s）", iteration + 1, max_iterations)
        return "reflect"
    return "finalize"


def build_graph(nodes: VolunteerNodes, checkpointer: Optional[Any] = None) -> Any:
    """用给定的节点集构建并编译图。"""
    workflow = StateGraph(VolunteerState)

    workflow.add_node("intent", nodes.intent)
    workflow.add_node("chitchat", nodes.chitchat)
    workflow.add_node("profile", nodes.profile)
    workflow.add_node("plan", nodes.plan)
    workflow.add_node("web_search", nodes.web_search)
    workflow.add_node("local_rag", nodes.local_rag)
    workflow.add_node("fuse", nodes.fuse)
    workflow.add_node("recommend", nodes.recommend)
    workflow.add_node("reflect", nodes.reflect)
    workflow.add_node("finalize", nodes.finalize)

    workflow.add_edge(START, "intent")
    workflow.add_conditional_edges(
        "intent",
        route_after_intent,
        {"chitchat": "chitchat", "volunteer": "profile"},
    )
    workflow.add_edge("chitchat", END)
    workflow.add_edge("profile", "plan")

    # 并行扇出：两路检索同时进行
    workflow.add_edge("plan", "web_search")
    workflow.add_edge("plan", "local_rag")

    # 汇聚：两条入边在同一 superstep 完成，fuse 只执行一次
    workflow.add_edge("web_search", "fuse")
    workflow.add_edge("local_rag", "fuse")

    workflow.add_edge("fuse", "recommend")
    workflow.add_conditional_edges(
        "recommend",
        route_after_recommend,
        {"reflect": "reflect", "finalize": "finalize"},
    )
    workflow.add_edge("reflect", "web_search")
    workflow.add_edge("reflect", "local_rag")
    workflow.add_edge("finalize", END)

    compiled = workflow.compile(checkpointer=checkpointer)
    logger.info("LangGraph 编译完成（节点数=%s，checkpointer=%s）", 10, bool(checkpointer))
    return compiled


__all__ = ["build_graph", "route_after_intent", "route_after_recommend"]
