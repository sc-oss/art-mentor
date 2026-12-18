"""本地 SQLite 兜底存储（本机默认实际运行的路径）。

定位：**不依赖任何外部服务**的持久化层，同时承担两个角色：

1. 短期记忆的默认后端（Redis 不可用 / 未配置时的兜底）；
2. 长期记忆（语义记忆 + 情景记忆）在 Milvus / PostgreSQL 不可用时的本地检索后端。

要点：

* 单文件数据库（`config.sqlite_file`），父目录自动创建；
* 四张表：`short_term_messages` / `short_term_summaries` / `memory_entries` / `user_profiles`；
* 线程安全：**每次操作独立连接**（`sqlite3.connect(path, timeout=10)`），
  写操作由进程内 `threading.Lock` 串行化，绝不共享连接、绝不设置 `check_same_thread=False`；
* 中文检索：不引入 jieba，用「CJK 字符二元组 + 英文数字词」的分词做重叠度打分，
  再叠加时间衰减与访问频次，得到 0-1 的相关度分数。
"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from langchain_core.messages import SystemMessage

from .base import BaseMemory, MemoryEntry, MemoryType, build_message, memory_type_of

logger = logging.getLogger("art_mentor.memory")

# --------------------------------------------------------------------------- #
# 通用小工具
# --------------------------------------------------------------------------- #
_ASCII_WORD_RE = re.compile(r"[a-zA-Z0-9_]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

#: 摘要系统消息前缀（对外统一格式，上层不必关心来源后端）
SUMMARY_PREFIX = "历史对话摘要："

#: 时间衰减半衰期（小时）：一周前的记忆权重衰减到约 0.37
TIME_DECAY_HOURS = 168.0

#: 写入被其他连接占用时的等待时间（秒）
_SQLITE_TIMEOUT = 10.0


def json_dumps(data: Any) -> str:
    """统一的 JSON 序列化（中文不转义）。"""
    return json.dumps(data, ensure_ascii=False, default=str)


def json_loads(text: Optional[str], default: Any = None) -> Any:
    """统一的 JSON 反序列化（失败返回 default，绝不抛异常）。"""
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def now_iso() -> str:
    """当前时间的 ISO 字符串（秒精度，便于排序与展示）。"""
    return datetime.now().isoformat(timespec="seconds")


def parse_dt(value: Any, default: Optional[datetime] = None) -> datetime:
    """宽容解析时间：datetime / ISO 字符串 / Unix 时间戳。"""
    fallback = default or datetime.now()
    if isinstance(value, datetime):
        return value
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value))
        except (OverflowError, OSError, ValueError):
            return fallback
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip())
        except ValueError:
            return fallback
    return fallback


def to_epoch(value: Any) -> float:
    """把时间值转成 Unix 时间戳（失败返回当前时间）。"""
    return parse_dt(value).timestamp()


def tokenize(text: str) -> List[str]:
    """极简中文分词：CJK 字符二元组 + 单字 + 英文/数字词。"""
    lowered = (text or "").lower()
    tokens: List[str] = _ASCII_WORD_RE.findall(lowered)
    cjk = _CJK_RE.findall(lowered)
    tokens.extend("".join(pair) for pair in zip(cjk, cjk[1:]))
    tokens.extend(cjk)
    return tokens


def keyword_score(query: str, text: str) -> float:
    """关键词相关度（0-1）：二元组重叠为主，完整子串命中额外加成。"""
    query = (query or "").strip()
    if not query or not text:
        return 0.0
    query_tokens = set(tokenize(query))
    text_tokens = set(tokenize(text))
    if not query_tokens or not text_tokens:
        return 0.0
    overlap = len(query_tokens & text_tokens) / len(query_tokens)
    bigrams = {token for token in query_tokens if len(token) == 2}
    bigram_hits = len(bigrams & text_tokens) / len(bigrams) if bigrams else 0.0
    bonus = 0.2 if query.lower() in text.lower() else 0.0
    return min(1.0, 0.5 * overlap + 0.3 * bigram_hits + bonus)


def time_decay(created_at: Any, *, half_life_hours: float = TIME_DECAY_HOURS) -> float:
    """时间衰减因子（0-1）：越新的记忆越接近 1。"""
    age_hours = max(0.0, (time.time() - to_epoch(created_at)) / 3600.0)
    if half_life_hours <= 0:
        return 1.0
    return math.exp(-age_hours * math.log(2) / half_life_hours)


def relevance_score(query: str, text: str, created_at: Any, access_count: int = 0) -> float:
    """综合打分：关键词相关度 60% + 时间衰减 30% + 访问热度 10%。"""
    access_bonus = min(math.log1p(max(0, access_count)) / 5.0, 1.0)
    return round(
        0.6 * keyword_score(query, text) + 0.3 * time_decay(created_at) + 0.1 * access_bonus, 6
    )


def merge_profile(existing: Optional[Dict[str, Any]], new_data: Dict[str, Any]) -> Dict[str, Any]:
    """合并用户画像：字典递归合并、列表去重拼接、其余字段直接覆盖。"""
    if not new_data:
        return dict(existing or {})
    if not existing:
        return dict(new_data)
    merged: Dict[str, Any] = dict(existing)
    for key, value in new_data.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = merge_profile(current, value)
        elif isinstance(current, list) and isinstance(value, list):
            seen: List[Any] = []
            for item in [*current, *value]:
                if item not in seen:
                    seen.append(item)
            merged[key] = seen
        elif value is None or value == "":
            continue
        else:
            merged[key] = value
    return merged


def normalize_content(content: Any) -> Any:
    """归一化条目内容：字符串原样返回，其余转成 JSON 友好结构。"""
    if isinstance(content, str):
        return content
    if isinstance(content, (dict, list)):
        return content
    return str(content or "")


# --------------------------------------------------------------------------- #
# SQLite 存储
# --------------------------------------------------------------------------- #
class SQLiteStore(BaseMemory):
    """基于单文件 SQLite 的记忆存储（短期 + 长期统一落库）。"""

    def __init__(self, db_path: Any) -> None:
        """初始化数据库文件与表结构。

        Args:
            db_path: 数据库文件路径（父目录不存在会自动创建）。
        """
        super().__init__(MemoryType.SEMANTIC)
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # 进程内写串行化：SQLite 本身允许并发读，但写入必须避免同连接竞争
        self._write_lock = threading.Lock()
        self.available = True
        self._init_schema()

    # ------------------------------------------------------------------ 连接
    def _connect(self) -> sqlite3.Connection:
        """创建一次操作用的独立连接（不跨线程复用）。"""
        connection = sqlite3.connect(str(self.db_path), timeout=_SQLITE_TIMEOUT)
        connection.row_factory = sqlite3.Row
        return connection

    def _init_schema(self) -> None:
        """建表 + 建索引（幂等）。"""
        try:
            with self._write_lock, self._connect() as connection:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=NORMAL")
                connection.execute(f"PRAGMA busy_timeout={int(_SQLITE_TIMEOUT * 1000)}")
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS short_term_messages (
                        id          INTEGER PRIMARY KEY AUTOINCREMENT,
                        tenant_id   TEXT NOT NULL,
                        user_id     TEXT NOT NULL,
                        thread_id   TEXT NOT NULL,
                        role        TEXT NOT NULL,
                        content     TEXT NOT NULL,
                        created_at  TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_stm_thread
                        ON short_term_messages(tenant_id, user_id, thread_id, id);
                    CREATE INDEX IF NOT EXISTS idx_stm_user
                        ON short_term_messages(tenant_id, user_id, id);

                    CREATE TABLE IF NOT EXISTS short_term_summaries (
                        tenant_id       TEXT NOT NULL,
                        user_id         TEXT NOT NULL,
                        thread_id       TEXT NOT NULL,
                        summary         TEXT NOT NULL DEFAULT '',
                        updated_at      TEXT NOT NULL,
                        archived_count  INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (tenant_id, user_id, thread_id)
                    );

                    CREATE TABLE IF NOT EXISTS memory_entries (
                        id            TEXT PRIMARY KEY,
                        tenant_id     TEXT NOT NULL,
                        user_id       TEXT NOT NULL,
                        thread_id     TEXT,
                        memory_type   TEXT NOT NULL,
                        namespace     TEXT,
                        content       TEXT NOT NULL,
                        summary       TEXT,
                        metadata      TEXT,
                        created_at    TEXT NOT NULL,
                        updated_at    TEXT NOT NULL,
                        access_count  INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS idx_me_scope
                        ON memory_entries(tenant_id, user_id, memory_type, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_me_namespace
                        ON memory_entries(tenant_id, user_id, namespace, created_at DESC);

                    CREATE TABLE IF NOT EXISTS user_profiles (
                        tenant_id   TEXT NOT NULL,
                        user_id     TEXT NOT NULL,
                        profile     TEXT NOT NULL,
                        updated_at  TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, user_id)
                    );

                    -- 助手消息的附件（如推荐卡片数据）：以回答内容哈希关联，供历史回放
                    CREATE TABLE IF NOT EXISTS message_artifacts (
                        tenant_id    TEXT NOT NULL,
                        user_id      TEXT NOT NULL,
                        thread_id    TEXT NOT NULL,
                        content_hash TEXT NOT NULL,
                        payload      TEXT NOT NULL,
                        created_at   TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, user_id, thread_id, content_hash)
                    );
                    """
                )
        except sqlite3.Error as exc:  # pragma: no cover - 磁盘/权限异常
            self.available = False
            logger.warning("SQLite 初始化失败（%s）：%s", self.db_path, exc)

    def close(self) -> None:
        """SQLite 无长连接，关闭操作为空实现（保持接口一致）。"""
        return None

    # ------------------------------------------------------------------ 行映射
    @staticmethod
    def _entry_from_row(row: sqlite3.Row) -> MemoryEntry:
        """把 `memory_entries` 行转成 `MemoryEntry`。"""
        raw_content = json_loads(row["content"], row["content"])
        return MemoryEntry(
            id=str(row["id"]),
            content=normalize_content(raw_content),
            memory_type=memory_type_of(row["memory_type"]),
            user_id=row["user_id"],
            thread_id=row["thread_id"],
            namespace=row["namespace"],
            metadata=json_loads(row["metadata"], {}) or {},
            summary=str(row["summary"] or ""),
            created_at=parse_dt(row["created_at"]),
            updated_at=parse_dt(row["updated_at"]),
            access_count=int(row["access_count"] or 0),
        )

    # ------------------------------------------------------------------ 短期记忆
    def add_message(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        role: str,
        content: str,
        created_at: Optional[str] = None,
    ) -> None:
        """写入一条短期记忆消息（role 只允许 user / assistant / system）。"""
        normalized_role = role if role in {"user", "assistant", "system"} else "user"
        try:
            with self._write_lock, self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO short_term_messages
                        (tenant_id, user_id, thread_id, role, content, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tenant_id,
                        user_id,
                        thread_id,
                        normalized_role,
                        str(content or ""),
                        created_at or now_iso(),
                    ),
                )
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 写入短期消息失败：%s", exc)

    def add_messages(
        self,
        messages: Sequence[Dict[str, str]],
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
    ) -> None:
        """批量写入短期记忆消息（一次连接、一次事务）。"""
        rows = [
            (
                tenant_id,
                user_id,
                thread_id,
                item.get("role") if item.get("role") in {"user", "assistant", "system"} else "user",
                str(item.get("content") or ""),
                now_iso(),
            )
            for item in messages
        ]
        if not rows:
            return
        try:
            with self._write_lock, self._connect() as connection:
                connection.executemany(
                    """
                    INSERT INTO short_term_messages
                        (tenant_id, user_id, thread_id, role, content, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 批量写入短期消息失败：%s", exc)

    def count_messages(self, *, tenant_id: str, user_id: str, thread_id: str) -> int:
        """统计某线程的消息总数。"""
        try:
            with self._connect() as connection:
                row = connection.execute(
                    """
                    SELECT COUNT(*) AS total FROM short_term_messages
                    WHERE tenant_id = ? AND user_id = ? AND thread_id = ?
                    """,
                    (tenant_id, user_id, thread_id),
                ).fetchone()
            return int(row["total"] if row else 0)
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 统计消息数失败：%s", exc)
            return 0

    def get_messages(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        limit: Optional[int] = None,
        include_summary: bool = True,
    ) -> List[Any]:
        """读取某线程的消息（时间正序），可选在首位插入摘要系统消息。"""
        rows: List[sqlite3.Row] = []
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    """
                    SELECT role, content FROM short_term_messages
                    WHERE tenant_id = ? AND user_id = ? AND thread_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (tenant_id, user_id, thread_id, int(limit) if limit and limit > 0 else -1),
                )
                rows = list(cursor.fetchall())
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 读取短期消息失败：%s", exc)
            return []
        messages = [build_message(row["role"], row["content"]) for row in reversed(rows)]
        if not include_summary:
            return messages
        summary = self.get_summary(tenant_id=tenant_id, user_id=user_id, thread_id=thread_id)
        if summary:
            return [SystemMessage(content=f"{SUMMARY_PREFIX}{summary}"), *messages]
        return messages

    def get_history(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        limit: int = 50,
    ) -> List[Dict[str, str]]:
        """读取完整对话历史（时间正序），返回 role / content / created_at。"""
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    """
                    SELECT role, content, created_at FROM short_term_messages
                    WHERE tenant_id = ? AND user_id = ? AND thread_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (tenant_id, user_id, thread_id, max(1, int(limit))),
                )
                rows = list(cursor.fetchall())
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 读取对话历史失败：%s", exc)
            return []
        return [
            {
                "role": row["role"],
                "content": row["content"],
                "created_at": row["created_at"],
            }
            for row in reversed(rows)
        ]

    def save_message_artifact(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        content_hash: str,
        payload: Dict[str, Any],
    ) -> None:
        """保存助手消息的附加数据（如冲/稳/保推荐卡片），以内容哈希关联。"""
        try:
            with self._write_lock, self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO message_artifacts
                        (tenant_id, user_id, thread_id, content_hash, payload, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, user_id, thread_id, content_hash)
                    DO UPDATE SET payload = excluded.payload
                    """,
                    (
                        tenant_id,
                        user_id,
                        thread_id,
                        content_hash,
                        json_dumps(payload),
                        now_iso(),
                    ),
                )
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 写入消息附件失败：%s", exc)

    def get_message_artifacts(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
    ) -> Dict[str, Dict[str, Any]]:
        """读取某线程的消息附件：content_hash -> payload。"""
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    """
                    SELECT content_hash, payload FROM message_artifacts
                    WHERE tenant_id = ? AND user_id = ? AND thread_id = ?
                    """,
                    (tenant_id, user_id, thread_id),
                ).fetchall()
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 读取消息附件失败：%s", exc)
            return {}
        artifacts: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            payload = json_loads(row["payload"], {})
            if isinstance(payload, dict):
                artifacts[str(row["content_hash"])] = payload
        return artifacts

    def set_summary(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        summary: str,
        archived_count: Optional[int] = None,
    ) -> None:
        """写入（或更新）某线程的压缩摘要。

        `archived_count` 记录该摘要已覆盖多少条早期消息（增量摘要水位），
        进程重启后仍能据此判断是否需要重新摘要。
        """
        if not (summary or "").strip():
            return
        count = max(0, int(archived_count or 0))
        try:
            with self._write_lock, self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO short_term_summaries
                        (tenant_id, user_id, thread_id, summary, updated_at, archived_count)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, user_id, thread_id)
                    DO UPDATE SET summary = excluded.summary,
                                  updated_at = excluded.updated_at,
                                  archived_count = excluded.archived_count
                    """,
                    (tenant_id, user_id, thread_id, summary.strip(), now_iso(), count),
                )
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 写入摘要失败：%s", exc)

    def get_summary(self, *, tenant_id: str, user_id: str, thread_id: str) -> str:
        """读取某线程的压缩摘要（不存在返回空串）。"""
        return str(self.get_summary_state(tenant_id=tenant_id, user_id=user_id, thread_id=thread_id)[0])

    def get_summary_state(
        self, *, tenant_id: str, user_id: str, thread_id: str
    ) -> Tuple[str, int]:
        """读取（摘要, 已覆盖的早期消息条数）。"""
        try:
            with self._connect() as connection:
                row = connection.execute(
                    """
                    SELECT summary, archived_count FROM short_term_summaries
                    WHERE tenant_id = ? AND user_id = ? AND thread_id = ?
                    """,
                    (tenant_id, user_id, thread_id),
                ).fetchone()
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 读取摘要失败：%s", exc)
            return "", 0
        if not row:
            return "", 0
        return str(row["summary"] or ""), int(row["archived_count"] or 0)

    def clear_thread(self, *, tenant_id: str, user_id: str, thread_id: str) -> bool:
        """清空某线程的消息与摘要，返回是否确有数据被删除。"""
        try:
            with self._write_lock, self._connect() as connection:
                cursor = connection.execute(
                    """
                    DELETE FROM short_term_messages
                    WHERE tenant_id = ? AND user_id = ? AND thread_id = ?
                    """,
                    (tenant_id, user_id, thread_id),
                )
                removed = cursor.rowcount or 0
                connection.execute(
                    """
                    DELETE FROM short_term_summaries
                    WHERE tenant_id = ? AND user_id = ? AND thread_id = ?
                    """,
                    (tenant_id, user_id, thread_id),
                )
            return removed > 0
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 清空线程失败：%s", exc)
            return False

    def list_threads(
        self,
        *,
        tenant_id: Optional[str] = None,
        user_id: Optional[str] = None,
        limit: int = 100,
    ) -> List[str]:
        """列出活跃线程（按最近消息时间倒序）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if tenant_id:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    f"""
                    SELECT thread_id, MAX(id) AS last_id FROM short_term_messages
                    {where}
                    GROUP BY thread_id
                    ORDER BY last_id DESC
                    LIMIT ?
                    """,
                    (*params, max(1, int(limit))),
                )
                rows = list(cursor.fetchall())
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 列出线程失败：%s", exc)
            return []
        return [str(row["thread_id"]) for row in rows if row["thread_id"]]

    # ------------------------------------------------------------------ 用户画像
    def save_profile(
        self,
        *,
        tenant_id: str,
        user_id: str,
        profile: Dict[str, Any],
        merge: bool = True,
    ) -> str:
        """写入用户画像，返回 user_id（画像以 (tenant,user) 为唯一键）。"""
        payload = dict(profile or {})
        if merge:
            payload = merge_profile(self.get_profile(tenant_id=tenant_id, user_id=user_id), payload)
        payload["_last_updated"] = now_iso()
        try:
            with self._write_lock, self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO user_profiles (tenant_id, user_id, profile, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(tenant_id, user_id)
                    DO UPDATE SET profile = excluded.profile, updated_at = excluded.updated_at
                    """,
                    (tenant_id, user_id, json_dumps(payload), now_iso()),
                )
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 写入用户画像失败：%s", exc)
        return user_id

    def get_profile(self, *, tenant_id: str, user_id: str) -> Dict[str, Any]:
        """读取用户画像（不存在返回空字典）。"""
        try:
            with self._connect() as connection:
                row = connection.execute(
                    """
                    SELECT profile FROM user_profiles
                    WHERE tenant_id = ? AND user_id = ?
                    """,
                    (tenant_id, user_id),
                ).fetchone()
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 读取用户画像失败：%s", exc)
            return {}
        if not row:
            return {}
        payload = json_loads(row["profile"], {})
        return payload if isinstance(payload, dict) else {}

    # ------------------------------------------------------------------ 长期记忆条目
    def save_entry(self, entry: MemoryEntry, *, tenant_id: str) -> str:
        """写入 / 更新一条长期记忆条目，返回条目 ID。"""
        now = now_iso()
        created_at = entry.created_at.isoformat() if isinstance(entry.created_at, datetime) else now
        updated_at = entry.updated_at.isoformat() if isinstance(entry.updated_at, datetime) else now
        try:
            with self._write_lock, self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO memory_entries
                        (id, tenant_id, user_id, thread_id, memory_type, namespace,
                         content, summary, metadata, created_at, updated_at, access_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        content = excluded.content,
                        summary = excluded.summary,
                        metadata = excluded.metadata,
                        updated_at = excluded.updated_at,
                        access_count = excluded.access_count
                    """,
                    (
                        entry.id,
                        tenant_id,
                        entry.user_id or "",
                        entry.thread_id,
                        entry.memory_type.value,
                        entry.namespace,
                        json_dumps(normalize_content(entry.content)),
                        entry.summary or "",
                        json_dumps(entry.metadata or {}),
                        created_at,
                        updated_at,
                        int(entry.access_count or 0),
                    ),
                )
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 写入记忆条目失败：%s", exc)
        return entry.id

    def get_entry(self, memory_id: str) -> Optional[MemoryEntry]:
        """按 ID 读取记忆条目。"""
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT * FROM memory_entries WHERE id = ?",
                    (memory_id,),
                ).fetchone()
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 读取记忆条目失败：%s", exc)
            return None
        return self._entry_from_row(row) if row else None

    def list_entries(
        self,
        *,
        tenant_id: str,
        user_id: str,
        memory_type: Optional[MemoryType] = None,
        namespace: Optional[str] = None,
        limit: int = 50,
    ) -> List[MemoryEntry]:
        """按租户 / 用户 / 类型 / 命名空间列出条目（时间倒序）。"""
        clauses = ["tenant_id = ?", "user_id = ?"]
        params: List[Any] = [tenant_id, user_id]
        if memory_type is not None:
            clauses.append("memory_type = ?")
            params.append(memory_type.value)
        if namespace:
            clauses.append("namespace = ?")
            params.append(namespace)
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    f"""
                    SELECT * FROM memory_entries
                    WHERE {' AND '.join(clauses)}
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (*params, max(1, int(limit))),
                )
                rows = list(cursor.fetchall())
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 列出记忆条目失败：%s", exc)
            return []
        return [self._entry_from_row(row) for row in rows]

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
        """「关键词 + 时间衰减」检索。

        不引入 jieba：对候选集（默认最近 500 条）用 CJK 二元组重叠度打分，
        叠加时间衰减与访问热度后排序；命中后顺带累加 `access_count`。

        过滤规则：
          * `query` 非空时，只返回**至少有一个关键词命中**的条目
            （否则时间衰减会把完全无关的记忆也顶上来）；
          * `query` 为空时退化为「最近 N 条」。
        """
        candidates = self.list_entries(
            tenant_id=tenant_id,
            user_id=user_id,
            memory_type=memory_type,
            namespace=namespace,
            limit=500,
        )
        if not candidates:
            return []
        limit = max(1, int(limit))
        query = str(query or "").strip()
        if not query:
            candidates.sort(key=lambda item: item.created_at.timestamp(), reverse=True)
            return candidates[:limit]
        scored: List[Tuple[float, MemoryEntry]] = []
        for entry in candidates:
            haystack = f"{entry.summary}\n{entry.text()}"
            if keyword_score(query, haystack) <= 0:
                continue
            score = relevance_score(query, haystack, entry.created_at, entry.access_count)
            scored.append((score, entry))
        scored.sort(key=lambda item: (item[0], item[1].created_at.timestamp()), reverse=True)
        hits = [entry for _score, entry in scored[:limit]]
        self.bump_access([entry.id for entry in hits])
        for entry in hits:
            entry.access_count += 1
        return hits

    def bump_access(self, memory_ids: Sequence[str]) -> None:
        """累加指定条目的访问计数（失败静默，不影响检索结果）。"""
        ids = [str(item) for item in memory_ids if item]
        if not ids:
            return
        try:
            with self._write_lock, self._connect() as connection:
                connection.executemany(
                    "UPDATE memory_entries SET access_count = access_count + 1 WHERE id = ?",
                    [(item,) for item in ids],
                )
        except sqlite3.Error:  # pragma: no cover
            return

    # ------------------------------------------------------------------ BaseMemory 接口
    def save(self, entry: MemoryEntry) -> str:
        """实现 `BaseMemory.save`：按 metadata.tenant_id 落库。"""
        tenant = str((entry.metadata or {}).get("tenant_id") or "default_tenant")
        return self.save_entry(entry, tenant_id=tenant)

    def get(self, memory_id: str) -> Optional[MemoryEntry]:
        """实现 `BaseMemory.get`。"""
        return self.get_entry(memory_id)

    def search(
        self,
        query: str,
        *,
        user_id: Optional[str] = None,
        namespace: Optional[str] = None,
        limit: int = 5,
        **kwargs: Any,
    ) -> List[MemoryEntry]:
        """实现 `BaseMemory.search`（额外支持 memory_type / tenant_id）。"""
        return self.search_entries(
            query,
            tenant_id=str(kwargs.get("tenant_id") or "default_tenant"),
            user_id=str(user_id or ""),
            memory_type=kwargs.get("memory_type"),
            namespace=namespace,
            limit=limit,
        )

    def delete(self, memory_id: str) -> bool:
        """实现 `BaseMemory.delete`。"""
        try:
            with self._write_lock, self._connect() as connection:
                cursor = connection.execute("DELETE FROM memory_entries WHERE id = ?", (memory_id,))
            return (cursor.rowcount or 0) > 0
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 删除记忆条目失败：%s", exc)
            return False

    def clear(self, *, user_id: Optional[str] = None, namespace: Optional[str] = None) -> int:
        """实现 `BaseMemory.clear`：按用户 / 命名空间清空条目，返回清除条数。"""
        clauses: List[str] = []
        params: List[Any] = []
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        if namespace:
            clauses.append("namespace = ?")
            params.append(namespace)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        try:
            with self._write_lock, self._connect() as connection:
                cursor = connection.execute(f"DELETE FROM memory_entries {where}", tuple(params))
            return int(cursor.rowcount or 0)
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 清空记忆条目失败：%s", exc)
            return 0

    def list_namespaces(self, *, user_id: Optional[str] = None) -> List[str]:
        """实现 `BaseMemory.list_namespaces`。"""
        clauses = ["namespace IS NOT NULL", "namespace != ''"]
        params: List[Any] = []
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    f"""
                    SELECT DISTINCT namespace FROM memory_entries
                    WHERE {' AND '.join(clauses)}
                    ORDER BY namespace
                    """,
                    tuple(params),
                )
                rows = list(cursor.fetchall())
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 列出命名空间失败：%s", exc)
            return []
        return [str(row["namespace"]) for row in rows if row["namespace"]]

    # ------------------------------------------------------------------ 统计
    def stats(self, *, tenant_id: Optional[str] = None, user_id: Optional[str] = None) -> Dict[str, Any]:
        """汇总本库的体量信息（供 `/health` 与调试使用）。"""
        result: Dict[str, Any] = {
            "short_term_messages": 0,
            "summaries": 0,
            "memory_entries": 0,
            "profiles": 0,
            "threads": 0,
        }
        clauses: List[str] = []
        params: List[Any] = []
        if tenant_id:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        if user_id:
            clauses.append("user_id = ?")
            params.append(user_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        try:
            with self._connect() as connection:
                for key, sql in (
                    ("short_term_messages", f"SELECT COUNT(*) AS c FROM short_term_messages {where}"),
                    ("summaries", f"SELECT COUNT(*) AS c FROM short_term_summaries {where}"),
                    ("memory_entries", f"SELECT COUNT(*) AS c FROM memory_entries {where}"),
                    ("profiles", f"SELECT COUNT(*) AS c FROM user_profiles {where}"),
                    (
                        "threads",
                        f"SELECT COUNT(DISTINCT thread_id) AS c FROM short_term_messages {where}",
                    ),
                ):
                    row = connection.execute(sql, tuple(params)).fetchone()
                    result[key] = int(row["c"] if row else 0)
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("SQLite 统计失败：%s", exc)
        result["file"] = self.db_path.name
        return result


def new_entry_id() -> str:
    """生成新的记忆条目 ID（统一出口，便于将来替换 ID 策略）。"""
    return str(uuid.uuid4())


__all__ = [
    "SUMMARY_PREFIX",
    "SQLiteStore",
    "TIME_DECAY_HOURS",
    "json_dumps",
    "json_loads",
    "keyword_score",
    "merge_profile",
    "new_entry_id",
    "normalize_content",
    "now_iso",
    "parse_dt",
    "relevance_score",
    "time_decay",
    "to_epoch",
    "tokenize",
]
