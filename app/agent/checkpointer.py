"""LangGraph checkpointer 构建与生命周期管理。

选择顺序（`CHECKPOINTER_BACKEND=auto` 时）：
    postgres -> redis -> memory

生命周期设计：
  * 连接的生命周期收进 `CheckpointerHandle`，由应用 lifespan 统一关闭，
    避免长跑服务里泄漏数据库连接；
  * 降级时明确记录实际使用的后端，供 /health 展示；
  * 连接不跨线程共享执行，由上层保证调用模型。
"""

from __future__ import annotations

import logging
import socket
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlparse

from .config import AppConfig

logger = logging.getLogger("art_mentor.checkpointer")


def _tcp_ok(host: str, port: int, timeout: float = 3.0) -> bool:
    if not host or not port:
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _split_dsn(dsn: str, default_port: int) -> tuple[str, int]:
    if not dsn:
        return "", 0
    if "://" in dsn:
        parsed = urlparse(dsn)
        return parsed.hostname or "", parsed.port or default_port
    if ":" in dsn:
        host, _, port = dsn.rpartition(":")
        if port.isdigit():
            return host, int(port)
    return dsn, default_port


@dataclass
class CheckpointerHandle:
    """包装 checkpointer，并持有需要显式关闭的上下文（连接池 / 客户端）。"""

    saver: Any
    backend: str
    _context: Optional[Any] = field(default=None, repr=False)
    _error: str = ""

    def close(self) -> None:
        if self._context is not None:
            try:
                self._context.__exit__(None, None, None)
            except Exception as exc:  # noqa: BLE001
                logger.warning("关闭 checkpointer(%s) 失败：%s", self.backend, exc)
            finally:
                self._context = None


def build_checkpointer(config: AppConfig) -> CheckpointerHandle:
    """按配置构建 checkpointer，任一后端不可用则逐级降级到内存。"""
    requested = (config.checkpointer_backend or "auto").lower()
    if requested not in {"auto", "postgres", "redis", "memory"}:
        logger.warning("未知的 CHECKPOINTER_BACKEND=%s，按 auto 处理", requested)
        requested = "auto"

    if requested in {"auto", "postgres"} and config.postgres_dsn:
        handle = _build_postgres(config)
        if handle is not None:
            return handle
        if requested == "postgres":
            logger.warning("Postgres checkpointer 不可用，降级为内存 checkpointer")

    if requested in {"auto", "redis"} and config.redis_url:
        handle = _build_redis(config)
        if handle is not None:
            return handle
        if requested == "redis":
            logger.warning("Redis checkpointer 不可用，降级为内存 checkpointer")

    return _build_memory()


def _build_postgres(config: AppConfig) -> Optional[CheckpointerHandle]:
    host, port = _split_dsn(config.postgres_dsn, 5432)
    if not _tcp_ok(host, port):
        logger.warning("PostgreSQL %s:%s 不可达，跳过 Postgres checkpointer", host, port)
        return None
    try:
        from langgraph.checkpoint.postgres import PostgresSaver

        context = PostgresSaver.from_conn_string(config.postgres_dsn)
        saver = context.__enter__()
        try:
            saver.setup()
        except Exception as exc:  # noqa: BLE001  表已存在等情况不算失败
            logger.info("PostgresSaver.setup() 提示：%s", exc)
        logger.info("LangGraph checkpointer = postgres")
        return CheckpointerHandle(saver=saver, backend="postgres", _context=context)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Postgres checkpointer 初始化失败：%s: %s", type(exc).__name__, exc)
        return None


def _build_redis(config: AppConfig) -> Optional[CheckpointerHandle]:
    parsed = urlparse(config.redis_url)
    if not _tcp_ok(parsed.hostname or "", parsed.port or 6379):
        logger.warning("Redis %s 不可达，跳过 Redis checkpointer", config.redis_url)
        return None
    try:
        from langgraph.checkpoint.redis import RedisSaver

        context = RedisSaver.from_conn_string(config.redis_url)
        saver = context.__enter__()
        try:
            saver.setup()
        except Exception as exc:  # noqa: BLE001
            logger.info("RedisSaver.setup() 提示：%s", exc)
        logger.info("LangGraph checkpointer = redis")
        return CheckpointerHandle(saver=saver, backend="redis", _context=context)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Redis checkpointer 初始化失败：%s: %s", type(exc).__name__, exc)
        return None


def _build_memory() -> CheckpointerHandle:
    from langgraph.checkpoint.memory import InMemorySaver

    logger.info("LangGraph checkpointer = memory（进程内，重启后会话历史不保留）")
    return CheckpointerHandle(saver=InMemorySaver(), backend="memory")


__all__ = ["CheckpointerHandle", "build_checkpointer"]
