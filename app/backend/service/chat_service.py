"""对话服务：HTTP 层与 Agent 运行时之间的桥。

职责：
  * 进程级单例运行时（懒初始化，双检锁）；
  * 把同步的 LangGraph `stream` 通过「工作线程 + asyncio 队列」桥接成 async 事件流；
  * 客户端断开时通过 `stop_event` 协作式取消，避免线程空转与多余的模型调用。

SSE 事件类型：status / route / phase / profile / sources / recommendation /
answer_delta / timing / final / error / done
"""

from __future__ import annotations

import asyncio
import logging
import threading
from functools import lru_cache
from typing import Any, AsyncIterator, Dict, Optional

from ...agent.runtime import AgentRuntime
from ..schemas import ChatRequest

logger = logging.getLogger("art_mentor.service")

# 流式正文会产生大量小事件，队列留足余量，避免丢弃进度/推荐事件
QUEUE_MAXSIZE = 2048
IDLE_TIMEOUT_SECONDS = 240.0

# 最终事件允许下发给前端的字段（白名单，避免把内部状态泄漏给客户端）
FINAL_FIELDS = (
    "query",
    "thread_id",
    "user_id",
    "route",
    "response_mode",
    "intent_category",
    "intent_reason",
    "answer",
    "profile",
    "profile_missing",
    "follow_up_questions",
    "recommendations",
    "recommendation_summary",
    "sources",
    "audit_flags",
    "stats",
    "iteration",
    "error",
    "cancelled",
)


class ChatService:
    """对话服务（一个进程一个实例）。"""

    def __init__(self, config_path: Optional[str] = None) -> None:
        self._config_path = config_path
        self._runtime: Optional[AgentRuntime] = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 运行时
    @property
    def runtime(self) -> AgentRuntime:
        """懒初始化运行时（首次请求承担初始化开销）。"""
        if self._runtime is None:
            with self._lock:
                if self._runtime is None:
                    logger.info("初始化 Agent 运行时…")
                    runtime = AgentRuntime.create(self._config_path)
                    runtime.ensure_ready()
                    self._runtime = runtime
        return self._runtime

    @property
    def initialized(self) -> bool:
        return self._runtime is not None and self._runtime._ready  # noqa: SLF001

    def health(self, *, deep: bool = False) -> Dict[str, Any]:
        """健康检查。deep=False 时不做重量级探测。"""
        if not self.initialized and not deep:
            return {
                "status": "ok",
                "initialized": False,
                "dependencies": {
                    "note": "运行时尚未初始化（首次对话时初始化）。访问 /health/deep 可强制探测依赖。"
                },
            }
        return {"status": "ok", "initialized": True, "dependencies": self.runtime.health()}

    # ------------------------------------------------------------------ 同步接口
    def run(self, request: ChatRequest) -> Dict[str, Any]:
        """一次性执行（同步，供 asyncio.to_thread 调用）。"""
        payload = self._payload(request)
        return self.runtime.run(**payload)

    def history(
        self,
        *,
        thread_id: str,
        user_id: str = "default_user",
        tenant_id: str = "default_tenant",
        limit: int = 50,
    ) -> Dict[str, Any]:
        return self.runtime.history(
            thread_id=thread_id, user_id=user_id, tenant_id=tenant_id, limit=limit
        )

    def reset(self, *, thread_id: str, user_id: str, tenant_id: str) -> bool:
        return self.runtime.reset_thread(thread_id=thread_id, user_id=user_id, tenant_id=tenant_id)

    def profile(self, *, user_id: str, tenant_id: str) -> Dict[str, Any]:
        return self.runtime.get_profile(user_id=user_id, tenant_id=tenant_id)

    def knowledge_stats(self) -> Dict[str, Any]:
        return self.runtime.knowledge_stats()

    def knowledge_search(self, query: str, k: Optional[int] = None) -> list[Dict[str, Any]]:
        return self.runtime.knowledge_search(query, k)

    def ingest(self, paths: Optional[list[str]] = None, *, rebuild: bool = False) -> Dict[str, Any]:
        return self.runtime.ingest(paths, rebuild=rebuild)

    def close(self) -> None:
        if self._runtime is not None:
            self._runtime.close()
            self._runtime = None

    # ------------------------------------------------------------------ 流式接口
    async def stream_events(self, request: ChatRequest) -> AsyncIterator[Dict[str, Any]]:
        """把一次对话执行过程转成事件流（供 SSE 下发）。"""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAXSIZE)
        stop_event = threading.Event()

        async def _put(event: Dict[str, Any]) -> None:
            if queue.full():
                # 丢弃最旧的事件（通常是进度事件），保证 final/done 一定能入队
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:  # pragma: no cover
                    pass
            queue.put_nowait(event)

        def emit(event: Dict[str, Any]) -> None:
            if loop.is_closed():
                return
            try:
                asyncio.run_coroutine_threadsafe(_put(event), loop)
            except RuntimeError:  # 事件循环已关闭
                pass

        payload = self._payload(request)

        def worker() -> None:
            try:
                result = self.runtime.stream(emit=emit, stop_event=stop_event, **payload)
                final_event = {"type": "final"}
                for key in FINAL_FIELDS:
                    if key in result:
                        final_event[key] = result[key]
                emit(final_event)
            except Exception as exc:  # noqa: BLE001
                logger.exception("流式执行失败")
                emit({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
            finally:
                emit({"type": "done"})

        thread = threading.Thread(target=worker, daemon=True, name=f"chat-{request.thread_id}")
        thread.start()
        logger.info(
            "开始流式对话 thread_id=%s user_id=%s query=%r",
            request.thread_id,
            request.user_id,
            request.query[:60],
        )

        yield {"type": "status", "message": "已接收，正在识别意图…"}
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=IDLE_TIMEOUT_SECONDS)
                except asyncio.TimeoutError:
                    yield {"type": "error", "message": f"执行超时（{IDLE_TIMEOUT_SECONDS:.0f}s 无进展）"}
                    break
                if not isinstance(event, dict):  # pragma: no cover
                    continue
                yield event
                if event.get("type") == "done":
                    # done 是**客户端可见**的结束哨兵（前端据此收尾），必须先下发再退出循环
                    break
        finally:
            # 客户端断开 / 正常结束：通知工作线程尽快收尾
            stop_event.set()

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _payload(request: ChatRequest) -> Dict[str, Any]:
        return {
            "query": request.query,
            "user_id": request.user_id,
            "thread_id": request.thread_id,
            "tenant_id": request.tenant_id,
            "profile": request.profile.model_dump(exclude_none=True) if request.profile else {},
            "max_iterations": request.max_iterations,
        }


@lru_cache(maxsize=1)
def get_chat_service() -> ChatService:
    """进程级单例（供 FastAPI Depends 使用）。"""
    from ..config.settings import AppSettings

    return ChatService(AppSettings().config_path)


def shutdown_chat_service() -> None:
    """应用退出时释放资源。"""
    if get_chat_service.cache_info().currsize:
        get_chat_service().close()
    get_chat_service.cache_clear()


__all__ = ["ChatService", "get_chat_service", "shutdown_chat_service"]
