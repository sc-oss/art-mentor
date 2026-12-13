"""可选外部后端：Redis 短期记忆 与 PostgreSQL 长期记忆。

设计原则：**容错优先**。

* 所有连接都在初始化时做一次 `ping()` / `SELECT 1` 校验，失败即把 `available`
  置为 `False` 并只 `logger.warning` 一次，由 `MemoryManager` 降级到 SQLite；
* 运行期任何后端异常都被吞掉（返回 None / False / 空列表），
  绝不会冒泡到上层变成 HTTP 500；
* 一旦运行期失败就**永久降级**（`_fail()` 标记），后续调用直接短路，不再重试连接，
  避免每次请求都卡在超时上；
* `redis` / `psycopg` / `psycopg_pool` 任一缺失时，对应后端直接不可用。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .base import MemoryEntry, MemoryType, SystemMessage, build_message, memory_type_of
from .sqlite_store import json_dumps, json_loads, merge_profile, new_entry_id, now_iso, parse_dt

logger = logging.getLogger("art_mentor.memory")


def _mask_dsn(value: str) -> str:
    """把连接串里的密码替换成 `***`，只用于日志（绝不明文输出凭据）。

    例：``redis://root:secret@host:6379/0`` → ``redis://root:***@host:6379/0``。
    """
    text = str(value or "")
    if "@" not in text or "//" not in text:
        return text
    try:
        scheme, rest = text.split("//", 1)
        credentials, host = rest.rsplit("@", 1)
        if ":" in credentials:
            user, _password = credentials.split(":", 1)
            credentials = f"{user}:***"
        else:
            credentials = "***"
        return f"{scheme}//{credentials}@{host}"
    except ValueError:  # pragma: no cover - 畸形 DSN 时不冒险输出
        return "<dsn>"

# --------------------------------------------------------------------------- #
# 可选依赖：缺失即降级，不抛 ImportError
# --------------------------------------------------------------------------- #
try:  # pragma: no cover - 依赖存在性由运行环境决定
    import redis as _redis_module
except Exception:  # noqa: BLE001
    _redis_module = None  # type: ignore[assignment]

try:  # pragma: no cover
    import psycopg as _psycopg_module
except Exception:  # noqa: BLE001
    _psycopg_module = None  # type: ignore[assignment]

try:  # pragma: no cover - 连接池是可选加速项
    from psycopg_pool import ConnectionPool as _ConnectionPool
except Exception:  # noqa: BLE001
    _ConnectionPool = None  # type: ignore[assignment]


# --------------------------------------------------------------------------- #
# Redis 短期记忆
# --------------------------------------------------------------------------- #
class RedisShortTermStore:
    """Redis 短期记忆后端（list + 摘要 string）。

    键格式：

    * 消息列表：``art:short:{tenant}:{user}:{thread}``（`RPUSH` 追加，`EXPIRE ttl`）
    * 对话摘要：``art:short:summary:{tenant}:{user}:{thread}``
    """

    #: 单线程最多保留的消息条数上限（防止 Redis 列表无限增长）
    HARD_LIMIT = 500

    def __init__(self, redis_url: str, *, ttl_seconds: int = 604800) -> None:
        """尝试连接 Redis 并校验可用性。

        Args:
            redis_url: 形如 ``redis://host:6379/0`` 的连接串。
            ttl_seconds: 键的过期时间（秒）。
        """
        self.redis_url = redis_url
        self.ttl_seconds = max(60, int(ttl_seconds or 604800))
        self.available = False
        self._client: Any = None
        if not redis_url or _redis_module is None:
            logger.warning("Redis 未配置或 redis 包缺失，短期记忆降级 SQLite")
            return
        try:
            client = _redis_module.Redis.from_url(redis_url, decode_responses=True)
            client.ping()
            self._client = client
            self.available = True
            logger.info("Redis 短期记忆已就绪：%s", _mask_dsn(redis_url))
        except Exception as exc:  # noqa: BLE001
            self._fail(f"Redis 连接失败（{_mask_dsn(redis_url)}），短期记忆降级 SQLite", exc)

    # ------------------------------------------------------------------ 内部
    def _fail(self, message: str, exc: Optional[BaseException] = None) -> None:
        """标记后端永久不可用：只在**首次**失败时记一条 warning，之后静默短路。"""
        if self.available or self._client is not None:
            logger.warning("%s：%s", message, exc if exc is not None else "未知错误")
        self.available = False
        self._client = None

    def _keys(self, tenant_id: str, user_id: str, thread_id: str) -> tuple[str, str]:
        """返回（消息键, 摘要键）。"""
        message_key = f"art:short:{tenant_id}:{user_id}:{thread_id}"
        return message_key, f"art:short:summary:{tenant_id}:{user_id}:{thread_id}"

    def _count_key(self, tenant_id: str, user_id: str, thread_id: str) -> str:
        """增量摘要水位的键（与摘要同 TTL）。"""
        return f"art:short:summary_count:{tenant_id}:{user_id}:{thread_id}"

    # ------------------------------------------------------------------ 写入
    def add_message(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        role: str,
        content: str,
    ) -> bool:
        """追加一条消息并刷新过期时间，成功返回 True。"""
        if not self.available or self._client is None:
            return False
        key, _ = self._keys(tenant_id, user_id, thread_id)
        try:
            payload = json_dumps(
                {
                    "role": role if role in {"user", "assistant", "system"} else "user",
                    "content": str(content or ""),
                    "created_at": now_iso(),
                }
            )
            pipe = self._client.pipeline()
            pipe.rpush(key, payload)
            pipe.ltrim(key, -self.HARD_LIMIT, -1)
            pipe.expire(key, self.ttl_seconds)
            pipe.execute()
            return True
        except Exception as exc:  # noqa: BLE001
            self._fail("Redis 写入失败，短期记忆永久降级 SQLite", exc)
            return False

    def add_messages(
        self,
        messages: Sequence[Dict[str, str]],
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
    ) -> bool:
        """批量追加消息，成功返回 True。"""
        if not messages:
            return True
        if not self.available or self._client is None:
            return False
        key, _ = self._keys(tenant_id, user_id, thread_id)
        try:
            payloads = [
                json_dumps(
                    {
                        "role": item.get("role") if item.get("role") in {"user", "assistant", "system"} else "user",
                        "content": str(item.get("content") or ""),
                        "created_at": now_iso(),
                    }
                )
                for item in messages
            ]
            pipe = self._client.pipeline()
            pipe.rpush(key, *payloads)
            pipe.ltrim(key, -self.HARD_LIMIT, -1)
            pipe.expire(key, self.ttl_seconds)
            pipe.execute()
            return True
        except Exception as exc:  # noqa: BLE001
            self._fail("Redis 批量写入失败，短期记忆永久降级 SQLite", exc)
            return False

    def set_summary(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        summary: str,
        archived_count: Optional[int] = None,
    ) -> bool:
        """写入对话摘要与增量摘要水位（两者同 TTL）。"""
        if not (summary or "").strip():
            return False
        if not self.available or self._client is None:
            return False
        _, summary_key = self._keys(tenant_id, user_id, thread_id)
        try:
            pipe = self._client.pipeline()
            pipe.set(summary_key, summary.strip(), ex=self.ttl_seconds)
            pipe.set(
                self._count_key(tenant_id, user_id, thread_id),
                str(max(0, int(archived_count or 0))),
                ex=self.ttl_seconds,
            )
            pipe.execute()
            return True
        except Exception as exc:  # noqa: BLE001
            self._fail("Redis 写入摘要失败，短期记忆永久降级 SQLite", exc)
            return False

    # ------------------------------------------------------------------ 读取
    def _load_raw(self, tenant_id: str, user_id: str, thread_id: str) -> List[Dict[str, Any]]:
        """读取线程内的消息原始字典列表（时间正序）。"""
        if not self.available or self._client is None:
            return []
        key, _ = self._keys(tenant_id, user_id, thread_id)
        try:
            raw = self._client.lrange(key, 0, -1) or []
        except Exception as exc:  # noqa: BLE001
            self._fail("Redis 读取失败，短期记忆永久降级 SQLite", exc)
            return []
        parsed: List[Dict[str, Any]] = []
        for item in raw:
            payload = json_loads(item, None)
            if isinstance(payload, dict):
                parsed.append(payload)
        return parsed

    def get_messages(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        limit: Optional[int] = None,
        include_summary: bool = True,
    ) -> List[Any]:
        """读取消息（返回 LangChain 消息对象），可选在首位插入摘要。"""
        parsed = self._load_raw(tenant_id, user_id, thread_id)
        if limit and limit > 0:
            parsed = parsed[-int(limit):]
        messages = [
            build_message(str(item.get("role") or "user"), str(item.get("content") or ""))
            for item in parsed
        ]
        if not include_summary:
            return messages
        summary = self.get_summary(tenant_id=tenant_id, user_id=user_id, thread_id=thread_id)
        if summary:
            return [SystemMessage(content=f"历史对话摘要：{summary}"), *messages]
        return messages

    def get_history(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        limit: int = 50,
    ) -> List[Dict[str, str]]:
        """读取完整对话历史（role / content / created_at，时间正序）。"""
        parsed = self._load_raw(tenant_id, user_id, thread_id)
        if limit and limit > 0:
            parsed = parsed[-int(limit):]
        return [
            {
                "role": str(item.get("role") or "user"),
                "content": str(item.get("content") or ""),
                "created_at": str(item.get("created_at") or ""),
            }
            for item in parsed
        ]

    def get_summary(self, *, tenant_id: str, user_id: str, thread_id: str) -> str:
        """读取对话摘要（失败 / 不存在返回空串）。"""
        return self.get_summary_state(tenant_id=tenant_id, user_id=user_id, thread_id=thread_id)[0]

    def get_summary_state(
        self, *, tenant_id: str, user_id: str, thread_id: str
    ) -> tuple[str, int]:
        """读取（摘要, 已覆盖的早期消息条数）。"""
        if not self.available or self._client is None:
            return "", 0
        _, summary_key = self._keys(tenant_id, user_id, thread_id)
        try:
            summary = self._client.get(summary_key)
            covered = self._client.get(self._count_key(tenant_id, user_id, thread_id))
        except Exception as exc:  # noqa: BLE001
            self._fail("Redis 读取摘要失败，短期记忆永久降级 SQLite", exc)
            return "", 0
        if not summary:
            return "", 0
        try:
            return str(summary), int(covered or 0)
        except (TypeError, ValueError):
            return str(summary), 0

    def count_messages(self, *, tenant_id: str, user_id: str, thread_id: str) -> int:
        """统计线程内消息条数。"""
        if not self.available or self._client is None:
            return 0
        key, _ = self._keys(tenant_id, user_id, thread_id)
        try:
            return int(self._client.llen(key) or 0)
        except Exception as exc:  # noqa: BLE001
            self._fail("Redis 统计失败，短期记忆永久降级 SQLite", exc)
            return 0

    # ------------------------------------------------------------------ 维护
    def trim(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        keep_last: int,
    ) -> bool:
        """只保留最近 `keep_last` 条消息（裁剪失败不影响主流程）。"""
        if not self.available or self._client is None:
            return False
        key, _ = self._keys(tenant_id, user_id, thread_id)
        try:
            self._client.ltrim(key, -max(1, int(keep_last)), -1)
            self._client.expire(key, self.ttl_seconds)
            return True
        except Exception as exc:  # noqa: BLE001
            self._fail("Redis 裁剪失败，短期记忆永久降级 SQLite", exc)
            return False

    def clear_thread(self, *, tenant_id: str, user_id: str, thread_id: str) -> bool:
        """删除线程的消息键、摘要键与水位键。"""
        if not self.available or self._client is None:
            return False
        key, summary_key = self._keys(tenant_id, user_id, thread_id)
        count_key = self._count_key(tenant_id, user_id, thread_id)
        try:
            removed = int(self._client.delete(key, summary_key, count_key) or 0)
            return removed > 0
        except Exception as exc:  # noqa: BLE001
            self._fail("Redis 删除失败，短期记忆永久降级 SQLite", exc)
            return False

    def list_threads(
        self,
        *,
        tenant_id: Optional[str] = None,
        user_id: Optional[str] = None,
        limit: int = 100,
    ) -> List[str]:
        """按 `art:short:*` 键模式列举活跃线程。"""
        if not self.available or self._client is None:
            return []
        if tenant_id and user_id:
            pattern = f"art:short:{tenant_id}:{user_id}:*"
        elif tenant_id:
            pattern = f"art:short:{tenant_id}:*"
        else:
            pattern = "art:short:*"
        try:
            keys: Iterable[str] = self._client.scan_iter(match=pattern, count=200)
        except Exception as exc:  # noqa: BLE001
            self._fail("Redis 列举线程失败，短期记忆永久降级 SQLite", exc)
            return []
        threads: List[str] = []
        for key in keys:
            parts = str(key).split(":")
            # 形如 art:short:{tenant}:{user}:{thread}；跳过 summary / summary_count 键
            if len(parts) < 5 or "summary" in parts:
                continue
            thread = parts[4]
            if thread and thread not in threads:
                threads.append(thread)
        return threads[: max(1, int(limit))]

    def close(self) -> None:
        """释放连接（失败静默）。"""
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass
        self._client = None
        self.available = False


# --------------------------------------------------------------------------- #
# PostgreSQL 长期记忆
# --------------------------------------------------------------------------- #
class PostgresLongTermStore:
    """PostgreSQL 长期记忆后端（语义记忆 / 情景记忆 / 用户画像 / 短期镜像）。

    使用 `psycopg`（v3）：优先用 `psycopg_pool.ConnectionPool`，
    池不可用时退回「每次操作新建连接」；DB 不可用时 `available=False`。
    """

    #: 建表语句（全部 `IF NOT EXISTS`，可重复执行）
    SCHEMA_STATEMENTS: tuple[str, ...] = (
        """
        CREATE TABLE IF NOT EXISTS memory_entries (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            thread_id TEXT,
            memory_type TEXT NOT NULL,
            namespace TEXT,
            content JSONB NOT NULL,
            summary TEXT,
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            access_count INTEGER NOT NULL DEFAULT 0
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_memory_entries_lookup
        ON memory_entries (tenant_id, user_id, memory_type, created_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_memory_entries_namespace
        ON memory_entries (tenant_id, user_id, namespace, created_at DESC)
        """,
        """
        CREATE TABLE IF NOT EXISTS user_profiles (
            tenant_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            profile JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (tenant_id, user_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS short_term_messages (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            thread_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_short_term_lookup
        ON short_term_messages (tenant_id, user_id, thread_id, created_at)
        """,
        """
        CREATE TABLE IF NOT EXISTS short_term_summaries (
            tenant_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            thread_id TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            archived_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (tenant_id, user_id, thread_id)
        )
        """,
        # 兼容早期已建表的环境（列不存在时补齐，重复执行安全）
        """
        ALTER TABLE short_term_summaries
        ADD COLUMN IF NOT EXISTS archived_count INTEGER NOT NULL DEFAULT 0
        """,
    )

    def __init__(self, dsn: str, *, pool_min: int = 1, pool_max: int = 4) -> None:
        """连接 PostgreSQL、建表并校验可用性。

        Args:
            dsn: 形如 ``postgresql://user:pass@host:5432/db`` 的连接串。
            pool_min: 连接池最小连接数。
            pool_max: 连接池最大连接数。
        """
        self.dsn = dsn
        self.available = False
        self._pool: Any = None
        if not dsn or _psycopg_module is None:
            logger.warning("PostgreSQL 未配置或 psycopg 包缺失，长期记忆降级 SQLite")
            return
        try:
            if _ConnectionPool is not None:
                self._pool = _ConnectionPool(
                    conninfo=dsn,
                    min_size=max(0, pool_min),
                    max_size=max(1, pool_max),
                    kwargs={"autocommit": True},
                    open=True,
                    timeout=8.0,
                )
                with self._pool.connection() as connection:
                    self._init_schema(connection)
            else:
                with _psycopg_module.connect(dsn, connect_timeout=8) as connection:
                    self._init_schema(connection)
                    connection.commit()
            self.available = True
            logger.info("PostgreSQL 长期记忆已就绪：%s", _mask_dsn(dsn))
        except Exception as exc:  # noqa: BLE001
            self.available = False
            self._pool = None
            logger.warning(
                "PostgreSQL 初始化失败（%s），长期记忆降级 SQLite：%s", _mask_dsn(dsn), exc
            )

    # ------------------------------------------------------------------ 内部
    def _init_schema(self, connection: Any) -> None:
        """执行建表语句（幂等）。"""
        with connection.cursor() as cursor:
            for statement in self.SCHEMA_STATEMENTS:
                cursor.execute(statement)

    def _fail(self, message: str, exc: BaseException) -> None:
        """标记后端永久不可用并记录一次 warning。"""
        logger.warning("%s：%s", message, exc)
        self.available = False
        self._pool = None

    def _connection(self) -> Any:
        """取得一个可用的连接（池优先；无池则新建）。"""
        if self._pool is not None:
            return self._pool.connection()
        return _psycopg_module.connect(self.dsn, connect_timeout=8)

    def _execute(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        fetch: str = "none",
    ) -> Any:
        """统一执行入口：失败即永久降级并返回 None / 空列表。"""
        if not self.available or _psycopg_module is None:
            return None if fetch == "one" else ([] if fetch == "all" else 0)
        try:
            with self._connection() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(sql, tuple(params))
                    if fetch == "one":
                        return cursor.fetchone()
                    if fetch == "all":
                        return list(cursor.fetchall())
                    return cursor.rowcount or 0
        except Exception as exc:  # noqa: BLE001
            self._fail("PostgreSQL 操作失败，长期记忆永久降级 SQLite", exc)
            return None if fetch == "one" else ([] if fetch == "all" else 0)

    # ------------------------------------------------------------------ 短期镜像
    def add_message(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        role: str,
        content: str,
    ) -> bool:
        """写入一条短期消息。"""
        result = self._execute(
            """
            INSERT INTO short_term_messages
                (id, tenant_id, user_id, thread_id, role, content, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, NOW())
            """,
            (
                new_entry_id(),
                tenant_id,
                user_id,
                thread_id,
                role if role in {"user", "assistant", "system"} else "user",
                str(content or ""),
            ),
        )
        return self.available and result is not None

    def get_messages(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        limit: Optional[int] = None,
        include_summary: bool = True,
    ) -> List[Any]:
        """读取消息（返回 LangChain 消息对象），可选在首位插入摘要。"""
        rows = self._execute(
            """
            SELECT role, content, created_at FROM (
                SELECT role, content, created_at, id FROM short_term_messages
                WHERE tenant_id = %s AND user_id = %s AND thread_id = %s
                ORDER BY created_at DESC, id DESC
                LIMIT %s
            ) AS recent
            ORDER BY created_at ASC
            """,
            (tenant_id, user_id, thread_id, int(limit) if limit and limit > 0 else 1000),
            fetch="all",
        ) or []
        messages = [build_message(str(row[0]), str(row[1])) for row in rows]
        if not include_summary:
            return messages
        summary = self.get_summary(tenant_id=tenant_id, user_id=user_id, thread_id=thread_id)
        if summary:
            return [SystemMessage(content=f"历史对话摘要：{summary}"), *messages]
        return messages

    def get_history(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        limit: int = 50,
    ) -> List[Dict[str, str]]:
        """读取完整对话历史（role / content / created_at，时间正序）。"""
        rows = self._execute(
            """
            SELECT role, content, created_at FROM (
                SELECT role, content, created_at, id FROM short_term_messages
                WHERE tenant_id = %s AND user_id = %s AND thread_id = %s
                ORDER BY created_at DESC, id DESC
                LIMIT %s
            ) AS recent
            ORDER BY created_at ASC
            """,
            (tenant_id, user_id, thread_id, max(1, int(limit))),
            fetch="all",
        ) or []
        return [
            {
                "role": str(row[0]),
                "content": str(row[1]),
                "created_at": row[2].isoformat() if hasattr(row[2], "isoformat") else str(row[2]),
            }
            for row in rows
        ]

    def set_summary(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        summary: str,
        archived_count: Optional[int] = None,
    ) -> bool:
        """写入（或更新）对话摘要，同时记录增量摘要水位。"""
        if not (summary or "").strip():
            return False
        result = self._execute(
            """
            INSERT INTO short_term_summaries
                (tenant_id, user_id, thread_id, summary, updated_at, archived_count)
            VALUES (%s, %s, %s, %s, NOW(), %s)
            ON CONFLICT (tenant_id, user_id, thread_id)
            DO UPDATE SET summary = EXCLUDED.summary,
                          updated_at = NOW(),
                          archived_count = EXCLUDED.archived_count
            """,
            (tenant_id, user_id, thread_id, summary.strip(), max(0, int(archived_count or 0))),
        )
        return self.available and result is not None

    def get_summary(self, *, tenant_id: str, user_id: str, thread_id: str) -> str:
        """读取对话摘要（不存在 / 失败返回空串）。"""
        return self.get_summary_state(tenant_id=tenant_id, user_id=user_id, thread_id=thread_id)[0]

    def get_summary_state(
        self, *, tenant_id: str, user_id: str, thread_id: str
    ) -> tuple[str, int]:
        """读取（摘要, 已覆盖的早期消息条数）。"""
        row = self._execute(
            """
            SELECT summary, archived_count FROM short_term_summaries
            WHERE tenant_id = %s AND user_id = %s AND thread_id = %s
            """,
            (tenant_id, user_id, thread_id),
            fetch="one",
        )
        if not row:
            return "", 0
        return str(row[0] or ""), int(row[1] or 0)

    def count_messages(self, *, tenant_id: str, user_id: str, thread_id: str) -> int:
        """统计线程内消息条数。"""
        row = self._execute(
            """
            SELECT COUNT(*) FROM short_term_messages
            WHERE tenant_id = %s AND user_id = %s AND thread_id = %s
            """,
            (tenant_id, user_id, thread_id),
            fetch="one",
        )
        return int(row[0]) if row else 0

    def clear_thread(self, *, tenant_id: str, user_id: str, thread_id: str) -> bool:
        """删除线程的消息与摘要。"""
        result = self._execute(
            """
            DELETE FROM short_term_messages
            WHERE tenant_id = %s AND user_id = %s AND thread_id = %s
            """,
            (tenant_id, user_id, thread_id),
        )
        self._execute(
            """
            DELETE FROM short_term_summaries
            WHERE tenant_id = %s AND user_id = %s AND thread_id = %s
            """,
            (tenant_id, user_id, thread_id),
        )
        return bool(result)

    def list_threads(
        self,
        *,
        tenant_id: Optional[str] = None,
        user_id: Optional[str] = None,
        limit: int = 100,
    ) -> List[str]:
        """按最近消息时间倒序列出线程。"""
        clauses: List[str] = []
        params: List[Any] = []
        if tenant_id:
            clauses.append("tenant_id = %s")
            params.append(tenant_id)
        if user_id:
            clauses.append("user_id = %s")
            params.append(user_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._execute(
            f"""
            SELECT thread_id, MAX(created_at) AS last_at FROM short_term_messages
            {where}
            GROUP BY thread_id
            ORDER BY last_at DESC
            LIMIT %s
            """,
            (*params, max(1, int(limit))),
            fetch="all",
        ) or []
        return [str(row[0]) for row in rows if row[0]]

    # ------------------------------------------------------------------ 用户画像
    def save_profile(
        self,
        *,
        tenant_id: str,
        user_id: str,
        profile: Dict[str, Any],
        merge: bool = True,
    ) -> bool:
        """写入用户画像（merge 时先读旧值再合并）。"""
        payload = dict(profile or {})
        if merge:
            existing = self.get_profile(tenant_id=tenant_id, user_id=user_id)
            if existing:
                payload = merge_profile(existing, payload)
        payload["_last_updated"] = now_iso()
        self._execute(
            """
            INSERT INTO user_profiles (tenant_id, user_id, profile, updated_at)
            VALUES (%s, %s, %s::jsonb, NOW())
            ON CONFLICT (tenant_id, user_id)
            DO UPDATE SET profile = EXCLUDED.profile, updated_at = NOW()
            """,
            (tenant_id, user_id, json_dumps(payload)),
        )
        return self.available

    def get_profile(self, *, tenant_id: str, user_id: str) -> Dict[str, Any]:
        """读取用户画像（不存在返回空字典）。"""
        row = self._execute(
            "SELECT profile FROM user_profiles WHERE tenant_id = %s AND user_id = %s",
            (tenant_id, user_id),
            fetch="one",
        )
        if not row:
            return {}
        payload = row[0]
        if isinstance(payload, str):
            payload = json_loads(payload, {})
        return payload if isinstance(payload, dict) else {}

    # ------------------------------------------------------------------ 长期记忆条目
    def save_entry(self, entry: MemoryEntry, *, tenant_id: str) -> str:
        """写入 / 更新一条长期记忆条目。"""
        content = entry.content if isinstance(entry.content, (dict, list)) else {"text": str(entry.content or "")}
        self._execute(
            """
            INSERT INTO memory_entries
                (id, tenant_id, user_id, thread_id, memory_type, namespace,
                 content, summary, metadata, created_at, updated_at, access_count)
            VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                content = EXCLUDED.content,
                summary = EXCLUDED.summary,
                metadata = EXCLUDED.metadata,
                updated_at = EXCLUDED.updated_at,
                access_count = EXCLUDED.access_count
            """,
            (
                entry.id,
                tenant_id,
                entry.user_id or "",
                entry.thread_id,
                entry.memory_type.value,
                entry.namespace,
                json_dumps(content),
                entry.summary or "",
                json_dumps(entry.metadata or {}),
                entry.created_at,
                entry.updated_at,
                int(entry.access_count or 0),
            ),
        )
        return entry.id

    def list_entries(
        self,
        *,
        tenant_id: str,
        user_id: str,
        memory_type: Optional[MemoryType] = None,
        namespace: Optional[str] = None,
        limit: int = 50,
    ) -> List[MemoryEntry]:
        """按条件列出条目（时间倒序）。"""
        clauses = ["tenant_id = %s", "user_id = %s"]
        params: List[Any] = [tenant_id, user_id]
        if memory_type is not None:
            clauses.append("memory_type = %s")
            params.append(memory_type.value)
        if namespace:
            clauses.append("namespace = %s")
            params.append(namespace)
        rows = self._execute(
            f"""
            SELECT id, user_id, thread_id, memory_type, namespace, content,
                   summary, metadata, created_at, updated_at, access_count
            FROM memory_entries
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (*params, max(1, int(limit))),
            fetch="all",
        ) or []
        return [self._entry_from_row(row) for row in rows]

    @staticmethod
    def _entry_from_row(row: Sequence[Any]) -> MemoryEntry:
        """把查询结果行转成 `MemoryEntry`。"""
        content = row[5]
        if isinstance(content, str):
            content = json_loads(content, content)
        if isinstance(content, dict) and set(content.keys()) == {"text"}:
            content = content["text"]
        metadata = row[7]
        if isinstance(metadata, str):
            metadata = json_loads(metadata, {})
        return MemoryEntry(
            id=str(row[0]),
            user_id=row[1],
            thread_id=row[2],
            memory_type=memory_type_of(row[3]),
            namespace=row[4],
            content=content,
            summary=str(row[6] or ""),
            metadata=metadata if isinstance(metadata, dict) else {},
            created_at=parse_dt(row[8]),
            updated_at=parse_dt(row[9]),
            access_count=int(row[10] or 0),
        )

    def search_entries(
        self,
        query: str,
        *,
        tenant_id: str,
        user_id: str,
        memory_type: Optional[MemoryType] = None,
        namespace: Optional[str] = None,
        limit: int = 5,
    ) -> List[MemoryEntry]:
        """子串匹配 + 时间倒序检索（真正的相关度排序交给上层打分）。"""
        clauses = ["tenant_id = %s", "user_id = %s"]
        params: List[Any] = [tenant_id, user_id]
        if memory_type is not None:
            clauses.append("memory_type = %s")
            params.append(memory_type.value)
        if namespace:
            clauses.append("namespace = %s")
            params.append(namespace)
        if query:
            clauses.append("(summary ILIKE %s OR content::text ILIKE %s)")
            pattern = f"%{query}%"
            params.extend([pattern, pattern])
        rows = self._execute(
            f"""
            SELECT id, user_id, thread_id, memory_type, namespace, content,
                   summary, metadata, created_at, updated_at, access_count
            FROM memory_entries
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (*params, max(1, int(limit))),
            fetch="all",
        ) or []
        return [self._entry_from_row(row) for row in rows]

    def stats(self, *, tenant_id: Optional[str] = None, user_id: Optional[str] = None) -> Dict[str, Any]:
        """汇总本库体量信息。"""
        result: Dict[str, Any] = {
            "short_term_messages": 0,
            "summaries": 0,
            "memory_entries": 0,
            "profiles": 0,
            "threads": 0,
        }
        for key, table, column in (
            ("short_term_messages", "short_term_messages", None),
            ("summaries", "short_term_summaries", None),
            ("memory_entries", "memory_entries", None),
            ("profiles", "user_profiles", None),
            ("threads", "short_term_messages", "thread_id"),
        ):
            clauses: List[str] = []
            params: List[Any] = []
            if tenant_id:
                clauses.append("tenant_id = %s")
                params.append(tenant_id)
            if user_id:
                clauses.append("user_id = %s")
                params.append(user_id)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            target = f"COUNT(DISTINCT {column})" if column else "COUNT(*)"
            row = self._execute(f"SELECT {target} FROM {table} {where}", tuple(params), fetch="one")
            result[key] = int(row[0]) if row else 0
        return result

    def close(self) -> None:
        """释放连接池（失败静默）。"""
        if self._pool is not None:
            try:
                self._pool.close()
            except Exception:  # noqa: BLE001
                pass
        self._pool = None
        self.available = False


__all__ = ["PostgresLongTermStore", "RedisShortTermStore"]
