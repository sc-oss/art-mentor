"""运行时装配：把配置、记忆、RAG、checkpointer、节点与图组装成一个可复用的运行时。

对外 API（后端 service 层只依赖这些）：
    AgentRuntime.create(config_path)        构建（懒加载，线程安全）
    runtime.stream(...)                     执行一次对话并逐节点回调事件（供 SSE）
    runtime.run(...)                        执行一次对话并返回最终结果
    runtime.history(...) / reset_thread()   会话历史与重置
    runtime.knowledge_stats/search/ingest   知识库运维
    runtime.health()                        依赖健康摘要
    runtime.close()                         释放 checkpointer 等资源
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .checkpointer import CheckpointerHandle, build_checkpointer
from .config import AppConfig
from .graph import build_graph
from .nodes import NODE_LABELS, VolunteerNodes
from .rag import RAGSystem, init_rag_system
from .state import create_initial_state

logger = logging.getLogger("art_mentor.runtime")

try:  # 记忆子系统单独实现，缺失时不影响主链路
    from .memory import build_memory_manager
except Exception as exc:  # noqa: BLE001  pragma: no cover
    logger.warning("记忆子系统不可用（导入失败）：%s", exc)
    build_memory_manager = None  # type: ignore[assignment]

RECURSION_LIMIT = 25


class AgentRuntime:
    """进程级运行时（一个进程一份图，多个会话共享）。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.memory: Any = None
        self.rag: Optional[RAGSystem] = None
        self.checkpointer: Optional[CheckpointerHandle] = None
        self.nodes: Optional[VolunteerNodes] = None
        self.graph: Any = None
        self._ready = False
        self._init_lock = threading.Lock()

    # ------------------------------------------------------------------ 构建
    @classmethod
    def create(cls, config_path: Optional[str] = None) -> "AgentRuntime":
        return cls(AppConfig.from_file(config_path))

    def ensure_ready(self) -> "AgentRuntime":
        """幂等初始化（首次请求触发；用锁保证并发安全）。"""
        if self._ready:
            return self
        with self._init_lock:
            if self._ready:
                return self
            self.rag = init_rag_system(self.config)
            if self.config.enable_memory and build_memory_manager is not None:
                try:
                    self.memory = build_memory_manager(self.config)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("记忆子系统初始化失败，已禁用：%s", exc)
                    self.memory = None
            self.checkpointer = build_checkpointer(self.config)
            self.nodes = VolunteerNodes(self.config, memory=self.memory, rag=self.rag)
            self.graph = build_graph(self.nodes, self.checkpointer.saver if self.checkpointer else None)
            self._ready = True
            logger.info(
                "运行时就绪：RAG=%s 记忆=%s checkpointer=%s 模型=%s",
                self.rag.backend if self.rag else "none",
                (self.memory.backend_info if self.memory else "disabled"),
                self.checkpointer.backend if self.checkpointer else "none",
                self.config.model,
            )
            return self

    # ------------------------------------------------------------------ 执行
    def _prepare(
        self,
        *,
        query: str,
        user_id: str,
        thread_id: str,
        tenant_id: str,
        profile: Optional[Dict[str, Any]],
        max_iterations: Optional[int],
        emit: Optional[Callable[[Dict[str, Any]], None]],
    ) -> tuple[Dict[str, Any], Dict[str, Any]]:
        self.ensure_ready()
        runtime_config = self.config.with_overrides(
            user_id=user_id or self.config.user_id,
            thread_id=thread_id or self.config.thread_id,
            tenant_id=tenant_id or self.config.tenant_id,
            max_iterations=int(max_iterations) if max_iterations else self.config.max_iterations,
        )
        memory_context = ""
        if runtime_config.enable_memory and self.memory is not None:
            try:
                memory_context = self.memory.build_personalized_prompt_context(
                    user_id=runtime_config.user_id,
                    thread_id=runtime_config.thread_id,
                    query=query,
                    tenant_id=runtime_config.tenant_id,
                    max_memories=runtime_config.memory_top_k,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("构建记忆上下文失败：%s", exc)

        # 上一轮路由上下文：供 intent 判断 followup / 继承推荐卡片
        previous_response_mode = ""
        previous_has_recommendations = False
        previous_recommendations: Dict[str, Any] = {}
        if runtime_config.enable_memory and self.memory is not None:
            try:
                previous = self.history(
                    thread_id=runtime_config.thread_id,
                    user_id=runtime_config.user_id,
                    tenant_id=runtime_config.tenant_id,
                    limit=12,
                )
                for message in reversed(previous.get("messages") or []):
                    if message.get("role") != "assistant":
                        continue
                    if not previous_response_mode:
                        previous_response_mode = str(message.get("response_mode") or "")
                    recs = message.get("recommendations") or {}
                    if (
                        not previous_has_recommendations
                        and isinstance(recs, dict)
                        and any(isinstance(items, list) and items for items in recs.values())
                    ):
                        previous_has_recommendations = True
                        previous_recommendations = recs
                    if previous_response_mode and previous_has_recommendations:
                        break
                if not previous_response_mode and previous_has_recommendations:
                    previous_response_mode = "recommend"
            except Exception as exc:  # noqa: BLE001
                logger.warning("读取上一轮路由上下文失败：%s", exc)

        state = create_initial_state(
            query,
            user_id=runtime_config.user_id,
            tenant_id=runtime_config.tenant_id,
            thread_id=runtime_config.thread_id,
            max_iterations=runtime_config.max_iterations,
            memory_context=memory_context,
            request_profile=profile or {},
            previous_response_mode=previous_response_mode,
            previous_has_recommendations=previous_has_recommendations,
            previous_recommendations=previous_recommendations,
        )
        run_config: Dict[str, Any] = {
            "configurable": {"thread_id": runtime_config.thread_id, "emit": emit},
            "recursion_limit": RECURSION_LIMIT,
        }
        return state, run_config

    def stream(
        self,
        *,
        query: str,
        user_id: str = "default_user",
        thread_id: str = "default",
        tenant_id: str = "default_tenant",
        profile: Optional[Dict[str, Any]] = None,
        max_iterations: Optional[int] = None,
        emit: Optional[Callable[[Dict[str, Any]], None]] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """执行一次对话，逐节点回调 `emit`，返回最终结果字典。

        `stop_event` 被置位时会在当前节点结束后停止（客户端断开时的协作式取消）。
        """
        started_at = time.perf_counter()
        state, run_config = self._prepare(
            query=query,
            user_id=user_id,
            thread_id=thread_id,
            tenant_id=tenant_id,
            profile=profile,
            max_iterations=max_iterations,
            emit=emit,
        )
        accumulated: Dict[str, Any] = dict(state)
        cancelled = False
        try:
            for update in self.graph.stream(state, run_config, stream_mode="updates"):
                if stop_event is not None and stop_event.is_set():
                    cancelled = True
                    logger.info("收到取消信号，停止执行 thread_id=%s", thread_id)
                    break
                for _node_name, node_output in (update or {}).items():
                    if isinstance(node_output, dict):
                        accumulated.update(node_output)
        except Exception as exc:  # noqa: BLE001
            logger.exception("图执行失败")
            accumulated["error"] = f"{type(exc).__name__}: {exc}"

        # 优先从 checkpointer 读取完整状态（更接近图的真实终态）
        try:
            snapshot = self.graph.get_state(run_config)
            values = getattr(snapshot, "values", None)
            if isinstance(values, dict) and values:
                accumulated.update(values)
        except Exception:  # noqa: BLE001
            pass

        result = self._build_result(accumulated, query=query, thread_id=thread_id, user_id=user_id)
        result["cancelled"] = cancelled
        self._persist(result, tenant_id=tenant_id, user_id=user_id, thread_id=thread_id, query=query)
        total_ms = int((time.perf_counter() - started_at) * 1000)
        total_event = {
            "type": "timing",
            "node": "total",
            "elapsed_ms": total_ms,
            "ok": not bool(result.get("error")),
            "thread_id": thread_id,
            "route": result.get("route", ""),
        }
        if callable(emit):
            try:
                emit(total_event)
            except Exception:  # noqa: BLE001
                logger.debug("发送 total timing 事件失败", exc_info=True)
        logger.info(
            "request_timing %s",
            json.dumps(
                {
                    **total_event,
                    "user_id": user_id,
                    "cancelled": cancelled,
                    "error": result.get("error", ""),
                    "slow": total_ms >= 15000,
                },
                ensure_ascii=False,
            ),
        )
        return result

    def run(
        self,
        *,
        query: str,
        user_id: str = "default_user",
        thread_id: str = "default",
        tenant_id: str = "default_tenant",
        profile: Optional[Dict[str, Any]] = None,
        max_iterations: Optional[int] = None,
    ) -> Dict[str, Any]:
        """同步执行（不回调事件），返回最终结果字典。"""
        state, run_config = self._prepare(
            query=query,
            user_id=user_id,
            thread_id=thread_id,
            tenant_id=tenant_id,
            profile=profile,
            max_iterations=max_iterations,
            emit=None,
        )
        try:
            final_state = self.graph.invoke(state, run_config)
        except Exception as exc:  # noqa: BLE001
            logger.exception("图执行失败")
            final_state = {**state, "error": f"{type(exc).__name__}: {exc}"}
        result = self._build_result(final_state or {}, query=query, thread_id=thread_id, user_id=user_id)
        result["cancelled"] = False
        self._persist(result, tenant_id=tenant_id, user_id=user_id, thread_id=thread_id, query=query)
        return result

    # ------------------------------------------------------------------ 结果
    @staticmethod
    def _build_result(
        state: Dict[str, Any], *, query: str, thread_id: str, user_id: str
    ) -> Dict[str, Any]:
        sources = list(state.get("source_index") or [])
        return {
            "query": query,
            "thread_id": thread_id,
            "user_id": user_id,
            "route": str(state.get("route") or ""),
            "response_mode": str(state.get("response_mode") or ""),
            "intent_category": str(state.get("intent_category") or ""),
            "intent_reason": str(state.get("intent_reason") or ""),
            "answer": str(state.get("answer") or state.get("answer_markdown") or ""),
            "profile": dict(state.get("profile") or {}),
            "profile_missing": list(state.get("profile_missing") or []),
            "follow_up_questions": list(state.get("follow_up_questions") or []),
            "recommendations": dict(state.get("recommendations") or {"chong": [], "wen": [], "bao": []}),
            "recommendation_summary": str(state.get("recommendation_summary") or ""),
            "sources": sources,
            "audit_flags": list(state.get("audit_flags") or []),
            "stats": dict(state.get("retrieval_stats") or {}),
            "iteration": int(state.get("iteration") or 0),
            "error": str(state.get("error") or ""),
        }

    def _persist(
        self, result: Dict[str, Any], *, tenant_id: str, user_id: str, thread_id: str, query: str
    ) -> None:
        if not self.config.enable_memory or self.memory is None:
            return
        try:
            self.memory.persist_turn(
                tenant_id=tenant_id,
                user_id=user_id,
                thread_id=thread_id,
                query=query,
                answer=str(result.get("answer") or ""),
                profile=result.get("profile") or None,
            )
            # 推荐卡片等附加数据：正文里不再列出院校，历史回放需要它们才能重新渲染卡片
            recommendations = result.get("recommendations") or {}
            response_mode = str(result.get("response_mode") or "")
            # 每轮都保存路由模式（含无卡片的 consult/followup/clarify），用于下一轮上下文继承
            if any(recommendations.values()) or response_mode:
                self.memory.save_message_artifact(
                    content=str(result.get("answer") or ""),
                    payload={
                        "recommendations": recommendations,
                        "summary": str(result.get("recommendation_summary") or ""),
                        "route": str(result.get("route") or ""),
                        "response_mode": response_mode,
                    },
                    user_id=user_id,
                    thread_id=thread_id,
                    tenant_id=tenant_id,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入会话记忆失败：%s", exc)

    # ------------------------------------------------------------------ 会话
    def history(
        self,
        *,
        thread_id: str,
        user_id: str = "default_user",
        tenant_id: str = "default_tenant",
        limit: int = 50,
    ) -> Dict[str, Any]:
        self.ensure_ready()
        messages: List[Dict[str, Any]] = []
        summary = ""
        profile: Dict[str, Any] = {}
        if self.memory is not None:
            try:
                messages = self.memory.get_history(
                    user_id=user_id, thread_id=thread_id, tenant_id=tenant_id, limit=limit
                )
                summary = self.memory.get_short_term_summary(
                    thread_id, user_id=user_id, tenant_id=tenant_id
                )
                profile = self.memory.get_user_profile(user_id, tenant_id=tenant_id) or {}
            except Exception as exc:  # noqa: BLE001
                logger.warning("读取会话历史失败：%s", exc)
            # 把历史助手消息的推荐卡片等附件挂回去（新版正文不列出院校，靠这里回放）
            try:
                artifacts = self.memory.get_message_artifacts(
                    user_id=user_id, thread_id=thread_id, tenant_id=tenant_id
                )
            except Exception as exc:  # noqa: BLE001
                artifacts = {}
                logger.warning("读取消息附件失败：%s", exc)
            if artifacts:
                for message in messages:
                    if message.get("role") != "assistant":
                        continue
                    digest = hashlib.sha256(
                        str(message.get("content") or "").encode("utf-8")
                    ).hexdigest()
                    artifact = artifacts.get(digest)
                    if not isinstance(artifact, dict):
                        continue
                    if artifact.get("response_mode"):
                        message["response_mode"] = str(artifact.get("response_mode") or "")
                    recs = artifact.get("recommendations") or {}
                    if isinstance(recs, dict) and any(
                        isinstance(items, list) and items for items in recs.values()
                    ):
                        message["recommendations"] = recs
                    if artifact.get("summary"):
                        message["summary"] = str(artifact.get("summary") or "")
        if not messages and self.checkpointer is not None:
            try:
                snapshot = self.graph.get_state({"configurable": {"thread_id": thread_id}})
                for message in (getattr(snapshot, "values", {}) or {}).get("messages", []) or []:
                    role = "user" if message.__class__.__name__ == "HumanMessage" else "assistant"
                    messages.append(
                        {"role": role, "content": str(getattr(message, "content", "")), "created_at": ""}
                    )
            except Exception:  # noqa: BLE001
                pass
        return {
            "thread_id": thread_id,
            "user_id": user_id,
            "summary": summary,
            "messages": messages,
            "profile": profile,
        }

    def reset_thread(
        self, *, thread_id: str, user_id: str = "default_user", tenant_id: str = "default_tenant"
    ) -> bool:
        self.ensure_ready()
        cleared = False
        if self.memory is not None:
            try:
                cleared = bool(
                    self.memory.clear_short_term(thread_id, user_id=user_id, tenant_id=tenant_id)
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("清空会话记忆失败：%s", exc)
        saver = self.checkpointer.saver if self.checkpointer else None
        for method_name in ("delete_thread", "delete"):
            method = getattr(saver, method_name, None)
            if callable(method):
                try:
                    method(thread_id)
                    cleared = True
                except Exception as exc:  # noqa: BLE001
                    logger.info("checkpointer.%s 调用失败（可忽略）：%s", method_name, exc)
                break
        return cleared

    def get_profile(self, *, user_id: str, tenant_id: str = "default_tenant") -> Dict[str, Any]:
        self.ensure_ready()
        if self.memory is None:
            return {}
        try:
            return self.memory.get_user_profile(user_id, tenant_id=tenant_id) or {}
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取画像失败：%s", exc)
            return {}

    # ------------------------------------------------------------------ 知识库
    def knowledge_stats(self) -> Dict[str, Any]:
        self.ensure_ready()
        return self.rag.stats() if self.rag else {"available": False}

    def knowledge_search(self, query: str, k: Optional[int] = None) -> List[Dict[str, Any]]:
        self.ensure_ready()
        if self.rag is None:
            return []
        results: List[Dict[str, Any]] = []
        for index, record in enumerate(self.rag.search(query, k), start=1):
            results.append(
                {
                    "source_id": f"LOC-{index}",
                    "doc_id": record.get("doc_id", ""),
                    "title": record.get("title", ""),
                    "snippet": record.get("snippet", ""),
                    "score": record.get("score", 0),
                    "metadata": record.get("metadata", {}),
                }
            )
        return results

    def ingest(self, paths: Optional[List[str]] = None, *, rebuild: bool = False) -> Dict[str, Any]:
        self.ensure_ready()
        if self.rag is None:
            return {"error": "RAG 未初始化"}
        targets = paths or [str(self.config.corpus_dir)]
        result = self.rag.ingest_paths(targets, rebuild=rebuild)
        try:
            from .tools import clear_search_cache

            clear_search_cache()
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理检索缓存失败：%s", exc)
        return result

    # ------------------------------------------------------------------ 健康
    def health(self) -> Dict[str, Any]:
        self.ensure_ready()
        llm_info: Dict[str, Any] = {
            "ok": bool(self.config.api_key) or self.config.llm_provider == "mock",
            "provider": self.config.llm_provider,
            "model": self.config.model,
        }
        if not llm_info["ok"]:
            llm_info["error"] = "未配置 DASHSCOPE_API_KEY"
        return {
            "llm": llm_info,
            "search": {
                "ok": bool(self.config.bocha_api_key) and self.config.web_search_provider == "bocha",
                "provider": self.config.web_search_provider,
                **({} if self.config.bocha_api_key else {"error": "未配置 BOCHA_API_KEY"}),
            },
            "rag": self.rag.health() if self.rag else {"ok": False, "error": "RAG 未初始化"},
            "memory": (
                {"ok": True, **self.memory.backend_info}
                if self.memory is not None
                else {"ok": False, "error": "记忆已禁用"}
            ),
            "checkpointer": self.checkpointer.backend if self.checkpointer else "none",
        }

    def close(self) -> None:
        if self.checkpointer is not None:
            self.checkpointer.close()
        if self.memory is not None:
            try:
                self.memory.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("关闭记忆子系统失败：%s", exc)
        self._ready = False


__all__ = ["AgentRuntime", "NODE_LABELS"]
