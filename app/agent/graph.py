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
  * `intent` 之后：`response_mode=clarify` 直接进 `clarify` 追问；`chitchat` 进自由对话；其余进主链路；
  * `fuse` 之后：仅 `response_mode=recommend` 走 `recommend`；consult/followup 直接进 `finalize`；
  * `recommend` 之后若仍有信息缺口且未达 `max_iterations`，走 `reflect` 补搜一轮（默认关闭）；
  * 循环由 `reflect` 的 iteration+1 与 `route_after_recommend` 共同收敛。
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, Dict, Optional

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from .nodes import VolunteerNodes
from .state import VolunteerState

logger = logging.getLogger("art_mentor.graph")


def _log_node_timing(state: VolunteerState, payload: Dict[str, Any]) -> None:
    """结构化耗时日志：node_timing {...}；失败时包含 error。"""
    record = {
        **payload,
        "thread_id": str(state.get("thread_id") or ""),
        "iteration": int(state.get("iteration") or 0),
        "slow": int(payload.get("elapsed_ms") or 0) >= 5000,
    }
    line = "node_timing %s" % json.dumps(record, ensure_ascii=False)
    if payload.get("ok", True):
        logger.info(line)
    else:
        logger.error(line)


def _timed_node(
    nodes: VolunteerNodes, name: str, fn: Callable[..., Any]
) -> Callable[..., Any]:
    """包装节点：测量 elapsed_ms，发出 timing SSE 事件并写结构化日志。"""

    def wrapped(state: VolunteerState, config: Optional[RunnableConfig] = None) -> Any:
        started = time.perf_counter()
        try:
            result = fn(state, config)
        except Exception as exc:  # noqa: BLE001 - 记录后继续抛出
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            payload: Dict[str, Any] = {
                "type": "timing",
                "node": name,
                "elapsed_ms": elapsed_ms,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}"[:300],
            }
            nodes._emit(config, payload)  # noqa: SLF001
            _log_node_timing(state, payload)
            raise
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        payload = {
            "type": "timing",
            "node": name,
            "elapsed_ms": elapsed_ms,
            "ok": True,
        }
        nodes._emit(config, payload)  # noqa: SLF001
        _log_node_timing(state, payload)
        return result

    wrapped.__name__ = f"timed_{name}"
    return wrapped


def route_after_intent(state: VolunteerState) -> str:
    """意图分流：clarify 先追问；chitchat 走闲聊，其余走志愿填报主链路。"""
    mode = str(state.get("response_mode") or "")
    if mode == "clarify":
        return "clarify"
    if mode == "chitchat" or str(state.get("route") or "") == "chitchat":
        return "chitchat"
    return "volunteer"


def route_after_fuse(state: VolunteerState) -> str:
    """证据融合后：仅 recommend 模式走 recommend；其余直接进 finalize。"""
    return "recommend" if str(state.get("response_mode") or "") == "recommend" else "finalize"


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

    workflow.add_node("intent", _timed_node(nodes, "intent", nodes.intent))
    workflow.add_node("clarify", _timed_node(nodes, "clarify", nodes.clarify))
    workflow.add_node("chitchat", _timed_node(nodes, "chitchat", nodes.chitchat))
    workflow.add_node("profile", _timed_node(nodes, "profile", nodes.profile))
    workflow.add_node("plan", _timed_node(nodes, "plan", nodes.plan))
    workflow.add_node("web_search", _timed_node(nodes, "web_search", nodes.web_search))
    workflow.add_node("local_rag", _timed_node(nodes, "local_rag", nodes.local_rag))
    workflow.add_node("fuse", _timed_node(nodes, "fuse", nodes.fuse))
    workflow.add_node("recommend", _timed_node(nodes, "recommend", nodes.recommend))
    workflow.add_node("reflect", _timed_node(nodes, "reflect", nodes.reflect))
    workflow.add_node("finalize", _timed_node(nodes, "finalize", nodes.finalize))

    workflow.add_edge(START, "intent")
    workflow.add_conditional_edges(
        "intent",
        route_after_intent,
        {"clarify": "clarify", "chitchat": "chitchat", "volunteer": "profile"},
    )
    workflow.add_edge("clarify", END)
    workflow.add_edge("chitchat", END)
    workflow.add_edge("profile", "plan")

    # 并行扇出：两路检索同时进行
    workflow.add_edge("plan", "web_search")
    workflow.add_edge("plan", "local_rag")

    # 汇聚：两条入边在同一 superstep 完成，fuse 只执行一次
    workflow.add_edge("web_search", "fuse")
    workflow.add_edge("local_rag", "fuse")

    workflow.add_conditional_edges(
        "fuse",
        route_after_fuse,
        {"recommend": "recommend", "finalize": "finalize"},
    )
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


__all__ = ["build_graph", "route_after_intent", "route_after_fuse", "route_after_recommend"]
