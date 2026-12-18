"""记忆管理器（门面）。

对上只暴露 `MemoryManager`：把「短期 / 语义 / 情景」三类记忆与四种后端
（Redis / PostgreSQL / Milvus / SQLite）编排成一套稳定的接口，
任何后端不可用都会**静默降级**到本地 SQLite，绝不让异常冒泡成 500。

本机（未配置 Redis / PostgreSQL / Milvus）实际路径：
    短期记忆 = sqlite，长期记忆 = sqlite，语义检索 = sqlite（关键词 + 时间衰减）。

主要约定：

* 短期记忆的消息**始终镜像一份到 SQLite**（本机唯一的持久化对话历史来源）；
* 超过 `short_term_summary_threshold` 条时，把较早的消息压缩成摘要写回
  `short_term_summaries`，`get_short_term_messages(include_summary=True)` 会以
  `SystemMessage("历史对话摘要：…")` 置于首位；
* `persist_turn` 用**规则抽取**（不额外调用 LLM）把「我叫 / 我偏好 / 我的目标」等
  写入语义记忆，避免给每个用户轮次叠加模型延迟。
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from langchain_core.messages import BaseMessage, SystemMessage

from ..config import AppConfig
from ..llm import build_chat_model, invoke_text
from .backends import PostgresLongTermStore, RedisShortTermStore
from .base import (
    MemoryEntry,
    MemoryType,
    content_of_message,
    role_of_message,
)
from .sqlite_store import (
    SUMMARY_PREFIX,
    SQLiteStore,
    json_dumps,
    new_entry_id,
    relevance_score,
)

logger = logging.getLogger("art_mentor.memory")

# --------------------------------------------------------------------------- #
# 规则抽取与 Prompt 拼装用的常量
# --------------------------------------------------------------------------- #
#: 触发记忆抽取的用户话术标记
MEMORY_TRIGGER_WORDS: Tuple[str, ...] = (
    "记住",
    "我叫",
    "我是",
    "我偏好",
    "我喜欢",
    "我不喜欢",
    "我的目标",
    "我的分数",
    "我打算",
    "我想报",
    "帮我记",
)

#: 偏好类标记
_PREFERENCE_MARKERS: Tuple[str, ...] = ("偏好", "喜欢", "不喜欢", "讨厌", "倾向", "优先", "想去", "想看")
#: 报考类标记
_APPLICATION_MARKERS: Tuple[str, ...] = ("报考", "志愿", "院校", "专业", "分数", "位次", "统考", "文化课", "校考")

#: 画像中不允许进入 Prompt 的敏感键（小写比较）
_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "dashscope_api_key",
        "bocha_api_key",
        "authorization",
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "cookie",
        "session",
        "private_key",
        "dsn",
        "redis_url",
        "postgres_dsn",
    }
)

#: 个性化上下文的总长度上限（字符）
CONTEXT_MAX_CHARS = 2500
#: 「最近对话」每条截断长度
RECENT_MESSAGE_MAX_CHARS = 200
#: 「相关记忆」每条截断长度
MEMORY_SNIPPET_MAX_CHARS = 160
#: 「最近对话」默认条数
RECENT_MESSAGE_COUNT = 5

_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;\n\r]+")
_LEADING_FILLER_RE = re.compile(r"^(?:请你?|帮我|麻烦你?|记得|一定要|要|请|记住)+")


def _truncate(text: str, limit: int) -> str:
    """按字符截断并补省略号。"""
    cleaned = " ".join(str(text or "").split())
    return cleaned if len(cleaned) <= limit else f"{cleaned[:limit]}…"


def _scrub_sensitive(data: Any) -> Any:
    """递归剔除画像中的密钥类字段与空值。"""
    if isinstance(data, dict):
        return {
            str(key): _scrub_sensitive(value)
            for key, value in data.items()
            if str(key).strip().lower() not in _SENSITIVE_KEYS and not str(key).startswith("_")
        }
    if isinstance(data, list):
        return [_scrub_sensitive(item) for item in data]
    return data


def _split_sentences(text: str) -> List[str]:
    """按中英文标点把一段话切成句子。"""
    return [item.strip() for item in _SENTENCE_SPLIT_RE.split(text or "") if item.strip()]


def extract_fact_candidates(query: str) -> List[Tuple[str, str]]:
    """从用户输入中用规则抽取可记忆的事实。

    只做字符串匹配（不调用任何模型），命中 `记住 / 我叫 / 我是 / 我偏好 / 我喜欢 /
    我的目标` 等标记时，取出所在句子并归类：

    Returns:
        ``[(namespace, fact_text), ...]``，例如 ``[("facts/偏好", "我喜欢杭州")]``。
    """
    text = str(query or "").strip()
    if not text or not any(word in text for word in MEMORY_TRIGGER_WORDS):
        return []
    candidates: List[Tuple[str, str]] = []
    seen: set[str] = set()
    for sentence in _split_sentences(text):
        if len(sentence) < 3 or not any(word in sentence for word in MEMORY_TRIGGER_WORDS):
            continue
        cleaned = _LEADING_FILLER_RE.sub("", sentence).strip() or sentence
        if cleaned in seen:
            continue
        seen.add(cleaned)
        if any(word in cleaned for word in _PREFERENCE_MARKERS):
            category = "偏好"
        elif any(word in cleaned for word in _APPLICATION_MARKERS):
            category = "报考"
        else:
            category = "基本"
        candidates.append((f"facts/{category}", cleaned[:500]))
    return candidates


def _make_summary_fn(config: AppConfig) -> Callable[[str, List[Dict[str, str]]], str]:
    """构造摘要函数：优先用 LLM，模型不可用时退化为规则拼接。

    返回的函数签名：`fn(已有摘要, 待压缩消息) -> 新摘要`，内部保证不抛异常。
    """

    def summarize(existing: str, history: Sequence[Dict[str, str]]) -> str:
        """压缩历史对话（失败时退回规则拼接）。"""
        if not history:
            return existing.strip()
        rule_based = _rule_based_summary(existing, history)
        try:
            model = build_chat_model(config, task="summary", temperature=0.1)
        except Exception as exc:  # noqa: BLE001 - 无 Key / 依赖缺失都走规则摘要
            logger.warning("摘要模型不可用，改用规则压缩摘要：%s", exc)
            return rule_based
        lines = [
            f"{'用户' if item.get('role') == 'user' else '助手'}：{item.get('content', '')}"
            for item in history
        ]
        system_prompt = (
            "你是对话压缩引擎。请把艺术生志愿填报助手的多轮对话压缩成客观摘要，"
            "保留考生画像、分数位次、偏好、结论与待办，不要编造未出现的信息。"
        )
        user_prompt = (
            f"已有摘要：{existing.strip() or '无'}\n\n"
            f"需要压缩的历史对话：\n{chr(10).join(lines)}\n\n"
            "请输出 100-300 字的中文摘要，只输出摘要正文。"
        )
        try:
            summary = invoke_text(model, system_prompt, user_prompt)
        except Exception as exc:  # noqa: BLE001
            logger.warning("摘要模型调用失败，改用规则压缩摘要：%s", exc)
            return rule_based
        summary = (summary or "").strip()
        return summary or rule_based

    return summarize


def _rule_based_summary(existing: str, history: Sequence[Dict[str, str]]) -> str:
    """规则摘要：按角色截断拼接，并限制总长度（无模型时的兜底）。"""
    parts: List[str] = []
    if existing.strip():
        parts.append(existing.strip())
    for item in history:
        role = "用户" if item.get("role") == "user" else "助手"
        content = " ".join(str(item.get("content") or "").split())
        if not content:
            continue
        parts.append(f"{role}：{_truncate(content, 80)}")
    merged = "\n".join(parts)
    return merged[-2000:]


class MemoryManager:
    """记忆门面：统一编排短期记忆、语义记忆、情景记忆与用户画像。"""

    def __init__(self, config: AppConfig) -> None:
        """按配置初始化各后端。

        任何一个后端初始化失败都会被吞掉并降级到 SQLite（只记 warning）。
        """
        self.config = config
        self.default_tenant_id: str = config.tenant_id or "default_tenant"
        self.default_user_id: str = config.user_id or "default_user"
        self.short_term_max_messages: int = max(2, int(config.short_term_max_messages or 30))
        self.short_term_summary_threshold: int = max(
            2, int(config.short_term_summary_threshold or 20)
        )
        # 增量摘要门控：距上次摘要又新增这么多条早期消息，才重新调用摘要模型。
        # 这直接决定「用户聊 N 轮会触发多少次摘要模型调用」，必须给足间隔。
        _summary_headroom = max(2, self.short_term_summary_threshold - self.short_term_max_messages)
        self.summary_trigger_gap: int = max(
            2,
            min(
                max(4, self.short_term_summary_threshold // 2),
                max(_summary_headroom * 4, self.short_term_max_messages // 2),
            ),
        )
        # 摘要水位持久化在 short_term_summaries.archived_count（跨进程有效）
        self._summary_in_progress: bool = False
        self.long_term_backend: str = (config.long_term_backend or "sqlite").strip().lower()
        self.short_term_backend: str = (config.short_term_backend or "sqlite").strip().lower()
        if self.long_term_backend not in {"postgres", "milvus", "sqlite", "disabled"}:
            self.long_term_backend = "sqlite"

        # 本地兜底存储：短期镜像 + 长期记忆的最终落点（必须最先就绪）
        self.sqlite: SQLiteStore = SQLiteStore(config.sqlite_file)

        # 可选后端
        self.redis: Optional[RedisShortTermStore] = None
        self.postgres: Optional[PostgresLongTermStore] = None
        self._redis_ready: bool = False
        self._postgres_ready: bool = False
        self._milvus_client: Any = None
        self._milvus_ready: bool = False
        self._milvus_failed: bool = False
        self._summary_fn: Callable[[str, List[Dict[str, str]]], str] = _make_summary_fn(config)

        self._init_redis()
        self._init_postgres()
        self._init_milvus()
        logger.info(
            "记忆子系统就绪 | short_term=%s | long_term=%s | semantic=%s",
            self.backend_info["short_term"],
            self.backend_info["long_term"],
            self.backend_info["semantic"],
        )

    # ------------------------------------------------------------------ 初始化
    def _init_redis(self) -> None:
        """初始化 Redis 短期记忆（未配置 / 连接失败则保持 None）。"""
        if self.short_term_backend != "redis":
            return
        try:
            store = RedisShortTermStore(
                self.config.redis_url, ttl_seconds=self.config.short_term_ttl_seconds
            )
        except Exception as exc:  # noqa: BLE001 - 构造异常也应降级
            logger.warning("Redis 初始化异常，短期记忆降级 SQLite：%s", exc)
            return
        if store.available:
            self.redis = store
            self._redis_ready = True

    def _init_postgres(self) -> None:
        """初始化 PostgreSQL 长期记忆（未配置 / 连接失败则保持 None）。"""
        if self.long_term_backend != "postgres":
            return
        try:
            store = PostgresLongTermStore(self.config.postgres_dsn)
        except Exception as exc:  # noqa: BLE001
            logger.warning("PostgreSQL 初始化异常，长期记忆降级 SQLite：%s", exc)
            return
        if store.available:
            self.postgres = store
            self._postgres_ready = True

    def _init_milvus(self) -> None:
        """初始化 Milvus 语义检索（未配置 / 连接失败则不启用）。"""
        if not self.config.enable_milvus or not self.config.milvus_host:
            return
        try:
            from pymilvus import Collection, CollectionSchema, DataType, FieldSchema, connections, utility
        except Exception as exc:  # noqa: BLE001 - 依赖缺失即降级
            self._milvus_failed = True
            logger.warning("pymilvus 不可用，语义检索降级 SQLite：%s", exc)
            return
        alias = "art_mentor_memory"
        try:
            connections.connect(
                alias=alias,
                host=self.config.milvus_host,
                port=str(self.config.milvus_port),
                timeout=3,
            )
            if not utility.has_collection(self.config.milvus_collection, using=alias):
                schema = CollectionSchema(
                    fields=[
                        FieldSchema(name="id", dtype=DataType.VARCHAR, is_primary=True, max_length=64),
                        FieldSchema(name="user_id", dtype=DataType.VARCHAR, max_length=128),
                        FieldSchema(name="thread_id", dtype=DataType.VARCHAR, max_length=128),
                        FieldSchema(name="memory_type", dtype=DataType.VARCHAR, max_length=32),
                        FieldSchema(name="namespace", dtype=DataType.VARCHAR, max_length=256),
                        FieldSchema(name="text", dtype=DataType.VARCHAR, max_length=8192),
                    ],
                    description="art-mentor 长期记忆（无向量字段，关键词检索兜底）",
                )
                Collection(self.config.milvus_collection, schema=schema, using=alias)
            self._milvus_client = Collection(self.config.milvus_collection, using=alias)
            self._milvus_client.load()
            self._milvus_ready = True
            logger.info("Milvus 语义检索已就绪 collection=%s", self.config.milvus_collection)
        except Exception as exc:  # noqa: BLE001
            self._milvus_failed = True
            self._milvus_ready = False
            self._milvus_client = None
            logger.warning("Milvus 初始化失败，语义检索降级 SQLite：%s", exc)

    # ------------------------------------------------------------------ 视图
    @property
    def backend_info(self) -> Dict[str, Any]:
        """当前实际生效的后端组合（用于 /health 与日志，不含任何密钥）。

        注意：运行期后端永久降级后这里必须如实反映（例如 Redis 挂掉后
        `short_term` 会变成 `sqlite`），否则 /health 会长期误导排查。
        """
        short_term = (
            self.redis
            if self._redis_ready and self.redis is not None and self.redis.available
            else None
        )
        long_term = (
            self.postgres
            if self._postgres_ready and self.postgres is not None and self.postgres.available
            else None
        )
        if self.long_term_backend == "disabled":
            long_term_name = "sqlite"
        else:
            long_term_name = "postgres" if long_term is not None else "sqlite"
        return {
            "short_term": "redis" if short_term is not None else "sqlite",
            "long_term": long_term_name,
            "semantic": "milvus" if self._milvus_ready and not self._milvus_failed else "sqlite",
            "available": bool(self.sqlite.available),
        }

    def _tenant(self, tenant_id: Optional[str]) -> str:
        return tenant_id or self.default_tenant_id

    def _active_short_store(self) -> Optional[Any]:
        """返回当前生效的短期记忆外部后端（无则 None，由 SQLite 兜底）。"""
        if self._redis_ready and self.redis is not None and self.redis.available:
            return self.redis
        if self._postgres_ready and self.postgres is not None and self.postgres.available:
            return self.postgres
        return None

    # ------------------------------------------------------------------ 短期记忆
    def add_short_term_message(
        self,
        thread_id: str,
        message: BaseMessage,
        *,
        user_id: str,
        tenant_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """追加一条短期记忆消息（同时镜像到 SQLite，再触发压缩检查）。"""
        role = role_of_message(message)
        content = content_of_message(message)
        self._append_message(
            tenant_id=self._tenant(tenant_id),
            user_id=user_id,
            thread_id=thread_id,
            role=role,
            content=content,
        )
        if metadata:
            logger.debug("短期消息附带 metadata（当前仅记录，不落库）：%s", sorted(metadata))

    def add_short_term_messages(
        self,
        thread_id: str,
        messages: List[BaseMessage],
        *,
        user_id: str,
        tenant_id: Optional[str] = None,
    ) -> None:
        """批量追加短期记忆消息（一次事务写入镜像，减少 SQLite 写放大）。"""
        if not messages:
            return
        tenant = self._tenant(tenant_id)
        rows = [
            {"role": role_of_message(item), "content": content_of_message(item)} for item in messages
        ]
        self.sqlite.add_messages(rows, tenant_id=tenant, user_id=user_id, thread_id=thread_id)
        active = self._active_short_store()
        if active is not None:
            active.add_messages(rows, tenant_id=tenant, user_id=user_id, thread_id=thread_id)
        self._maybe_summarize(tenant_id=tenant, user_id=user_id, thread_id=thread_id)

    def _append_message(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        role: str,
        content: str,
    ) -> None:
        """写入单条消息：SQLite 永远是持久化主线，Redis / PostgreSQL 为加速层。"""
        self.sqlite.add_message(
            tenant_id=tenant_id,
            user_id=user_id,
            thread_id=thread_id,
            role=role,
            content=content,
        )
        active = self._active_short_store()
        if active is not None:
            active.add_message(
                tenant_id=tenant_id,
                user_id=user_id,
                thread_id=thread_id,
                role=role,
                content=content,
            )
        self._maybe_summarize(tenant_id=tenant_id, user_id=user_id, thread_id=thread_id)

    def _maybe_summarize(self, *, tenant_id: str, user_id: str, thread_id: str) -> None:
        """消息写入后的压缩检查（`persist_turn` 每轮调用两次：user + assistant 各一次）。

        * 本地后端（SQLite）：保留完整历史、没有裁剪动作，走本地摘要分支；
        * 外部后端（Redis / PostgreSQL）：消息会被裁剪，需按阈值压缩，
          同一轮里最多检查一次（`_summary_in_progress` 去重）。

        增量门控：距上次摘要（水位记录在 `short_term_summaries.archived_count`）
        又新增了至少 `summary_trigger_gap` 条早期消息时才重新摘要，避免把阈值之后的
        每条消息都变成一次摘要模型调用。
        """
        active = self._active_short_store()
        if active is None:
            self._maybe_summarize_local(tenant_id=tenant_id, user_id=user_id, thread_id=thread_id)
            return
        if self._summary_in_progress:
            # 同一轮内已完成检查（例如 user/assistant 两条消息），不重复压缩
            return
        self._summary_in_progress = True
        try:
            self._summarize_external(active, tenant_id=tenant_id, user_id=user_id, thread_id=thread_id)
        finally:
            self._summary_in_progress = False

    def _summarize_external(
        self, active: Any, *, tenant_id: str, user_id: str, thread_id: str
    ) -> None:
        """对 Redis / PostgreSQL 后端做增量压缩（保留最近 `short_term_summary_threshold` 条）。"""
        total = active.count_messages(tenant_id=tenant_id, user_id=user_id, thread_id=thread_id)
        keep = self.short_term_summary_threshold
        if total <= keep:
            return
        archived = active.get_history(
            tenant_id=tenant_id, user_id=user_id, thread_id=thread_id, limit=total
        )
        older = archived[:-keep] if keep < len(archived) else []
        if not older:
            return
        existing, covered = self._summary_state(active, tenant_id, user_id, thread_id)
        if existing.strip() and len(older) - covered < self.summary_trigger_gap:
            return
        try:
            summary = self._summary_fn(existing, older)
        except Exception as exc:  # noqa: BLE001 - 摘要失败不能影响主流程
            logger.warning("生成对话摘要失败，跳过本次压缩：%s", exc)
            return
        if not summary.strip():
            return
        self._store_summary(
            active,
            tenant_id=tenant_id,
            user_id=user_id,
            thread_id=thread_id,
            summary=summary,
            covered=len(older),
            keep=keep,
        )

    def _store_summary(
        self,
        active: Any,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        summary: str,
        covered: int,
        keep: int,
    ) -> None:
        """把摘要与水位写入本地与外部后端，并裁剪外部后端的历史消息。"""
        self.sqlite.set_summary(
            tenant_id=tenant_id,
            user_id=user_id,
            thread_id=thread_id,
            summary=summary,
            archived_count=covered,
        )
        active.set_summary(
            tenant_id=tenant_id,
            user_id=user_id,
            thread_id=thread_id,
            summary=summary,
            archived_count=covered,
        )
        if isinstance(active, RedisShortTermStore):
            active.trim(
                tenant_id=tenant_id, user_id=user_id, thread_id=thread_id, keep_last=keep
            )
        else:
            self._trim_postgres(
                tenant_id=tenant_id, user_id=user_id, thread_id=thread_id, keep_last=keep
            )
        logger.debug("线程 %s 已增量压缩历史消息至 %d 条", thread_id, covered)

    def _maybe_summarize_local(self, *, tenant_id: str, user_id: str, thread_id: str) -> None:
        """本地后端（SQLite）的增量摘要：不删除历史，仅按间隔更新摘要。"""
        total = self.sqlite.count_messages(tenant_id=tenant_id, user_id=user_id, thread_id=thread_id)
        keep = self.short_term_summary_threshold
        if total <= keep:
            return
        archived = self.sqlite.get_history(
            tenant_id=tenant_id, user_id=user_id, thread_id=thread_id, limit=total
        )
        older = archived[:-keep] if keep < len(archived) else []
        if not older:
            return
        existing, covered = self.sqlite.get_summary_state(
            tenant_id=tenant_id, user_id=user_id, thread_id=thread_id
        )
        if existing.strip() and len(older) - covered < self.summary_trigger_gap:
            return
        try:
            summary = self._summary_fn(existing, older)
        except Exception as exc:  # noqa: BLE001 - 摘要失败不能影响主流程
            logger.warning("生成对话摘要失败，跳过本次压缩：%s", exc)
            return
        if not summary.strip():
            return
        self.sqlite.set_summary(
            tenant_id=tenant_id,
            user_id=user_id,
            thread_id=thread_id,
            summary=summary,
            archived_count=len(older),
        )
        logger.debug("线程 %s 本地摘要已更新至 %d 条", thread_id, len(older))

    def _summary_state(
        self, active: Any, tenant_id: str, user_id: str, thread_id: str
    ) -> Tuple[str, int]:
        """读取（摘要, 已覆盖的早期消息条数）：外部后端优先，缺失时回本地。"""
        summary, covered = "", 0
        try:
            summary, covered = active.get_summary_state(
                tenant_id=tenant_id, user_id=user_id, thread_id=thread_id
            )
        except Exception as exc:  # noqa: BLE001 - 外部后端失败不影响摘要读取
            logger.warning("读取外部后端摘要失败，回退 SQLite：%s", exc)
        if summary:
            return summary, covered
        return self.sqlite.get_summary_state(
            tenant_id=tenant_id, user_id=user_id, thread_id=thread_id
        )

    def _trim_postgres(self, *, tenant_id: str, user_id: str, thread_id: str, keep_last: int) -> None:
        """PostgreSQL 短期镜像裁剪：保留最近 `keep_last` 条。"""
        if self.postgres is None:
            return
        self.postgres._execute(
            """
            DELETE FROM short_term_messages
            WHERE tenant_id = %s AND user_id = %s AND thread_id = %s
              AND id NOT IN (
                  SELECT id FROM short_term_messages
                  WHERE tenant_id = %s AND user_id = %s AND thread_id = %s
                  ORDER BY created_at DESC, id DESC
                  LIMIT %s
              )
            """,
            (tenant_id, user_id, thread_id, tenant_id, user_id, thread_id, max(1, keep_last)),
        )

    def get_short_term_messages(
        self,
        thread_id: str,
        *,
        user_id: str,
        tenant_id: Optional[str] = None,
        last_n: Optional[int] = None,
        include_summary: bool = True,
    ) -> List[BaseMessage]:
        """读取短期记忆（时间正序），可选在首位插入历史摘要系统消息。"""
        tenant = self._tenant(tenant_id)
        limit = int(last_n) if last_n and last_n > 0 else self.short_term_max_messages
        store, kind = self._short_read_target(tenant, user_id, thread_id)
        messages = store.get_messages(
            tenant_id=tenant,
            user_id=user_id,
            thread_id=thread_id,
            limit=limit,
            include_summary=False,
        )
        if kind != "sqlite":
            fallback = self.sqlite.get_messages(
                tenant_id=tenant,
                user_id=user_id,
                thread_id=thread_id,
                limit=limit,
                include_summary=False,
            )
            # 外部后端异常可能返回空（降级后不 switch），此时用 SQLite 镜像补全
            if len(fallback) > len(messages):
                messages = fallback
        if not include_summary:
            return messages
        summary = self.get_short_term_summary(thread_id, user_id=user_id, tenant_id=tenant)
        if summary:
            return [SystemMessage(content=f"{SUMMARY_PREFIX}{summary}"), *messages]
        return messages

    def _short_read_target(
        self, tenant_id: str, user_id: str, thread_id: str
    ) -> Tuple[Any, str]:
        """选择读取短期记忆的后端：外部后端优先，SQLite 兜底。"""
        active = self._active_short_store()
        if active is not None:
            kind = "redis" if isinstance(active, RedisShortTermStore) else "postgres"
            return active, kind
        return self.sqlite, "sqlite"

    def get_short_term_summary(
        self,
        thread_id: str,
        *,
        user_id: str,
        tenant_id: Optional[str] = None,
    ) -> str:
        """读取线程的历史对话摘要（无则空串）。"""
        tenant = self._tenant(tenant_id)
        active = self._active_short_store()
        if active is not None:
            summary = active.get_summary(tenant_id=tenant, user_id=user_id, thread_id=thread_id)
            if summary:
                return summary
        return self.sqlite.get_summary(tenant_id=tenant, user_id=user_id, thread_id=thread_id)

    def clear_short_term(
        self,
        thread_id: str,
        *,
        user_id: str,
        tenant_id: Optional[str] = None,
    ) -> bool:
        """清空某线程的短期记忆（消息 + 摘要），返回是否有数据被删除。"""
        tenant = self._tenant(tenant_id)
        removed = self.sqlite.clear_thread(tenant_id=tenant, user_id=user_id, thread_id=thread_id)
        if self.redis is not None and self.redis.available:
            removed = (
                self.redis.clear_thread(tenant_id=tenant, user_id=user_id, thread_id=thread_id)
                or removed
            )
        if self.postgres is not None and self.postgres.available:
            removed = (
                self.postgres.clear_thread(tenant_id=tenant, user_id=user_id, thread_id=thread_id)
                or removed
            )
        return bool(removed)

    def list_active_threads(
        self,
        *,
        user_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> List[str]:
        """列出活跃线程（外部后端优先，SQLite 合并结果）。"""
        tenant = tenant_id or self.default_tenant_id
        threads: List[str] = []
        active = self._active_short_store()
        if active is not None:
            try:
                threads = list(active.list_threads(tenant_id=tenant, user_id=user_id, limit=100))
            except Exception as exc:  # noqa: BLE001 - 列举失败不影响本地结果
                logger.warning("列举外部后端线程失败，改用 SQLite：%s", exc)
        if not threads:
            threads = self.sqlite.list_threads(tenant_id=tenant, user_id=user_id, limit=100)
        return threads

    # ------------------------------------------------------------------ 用户画像
    def save_user_profile(
        self,
        user_id: str,
        profile: Dict[str, Any],
        *,
        tenant_id: Optional[str] = None,
        merge: bool = True,
    ) -> str:
        """保存考生画像（默认与原画像合并），返回 user_id。"""
        tenant = self._tenant(tenant_id)
        payload = dict(profile or {})
        # 画像同时写入本地与（可选的）PostgreSQL，保证任一后端可用时可读
        self.sqlite.save_profile(
            tenant_id=tenant, user_id=user_id, profile=payload, merge=merge
        )
        if self.postgres is not None and self.postgres.available:
            self.postgres.save_profile(
                tenant_id=tenant, user_id=user_id, profile=payload, merge=merge
            )
        return user_id

    def get_user_profile(
        self,
        user_id: str,
        *,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """读取考生画像（外部后端优先，缺失时回本地）。"""
        tenant = self._tenant(tenant_id)
        if self.postgres is not None and self.postgres.available:
            profile = self.postgres.get_profile(tenant_id=tenant, user_id=user_id)
            if profile:
                return profile
        return self.sqlite.get_profile(tenant_id=tenant, user_id=user_id)

    # ------------------------------------------------------------------ 语义记忆
    def save_fact(
        self,
        user_id: str,
        fact: str,
        *,
        category: Optional[str] = None,
        tenant_id: Optional[str] = None,
        thread_id: Optional[str] = None,
    ) -> str:
        """写入一条事实（语义记忆），命名空间形如 `facts/偏好`。"""
        tenant = self._tenant(tenant_id)
        category_name = (category or "基本").strip() or "基本"
        entry = MemoryEntry(
            id=new_entry_id(),
            content=str(fact or "").strip(),
            memory_type=MemoryType.SEMANTIC,
            user_id=user_id,
            thread_id=thread_id,
            namespace=f"facts/{category_name}",
            summary=str(fact or "").strip()[:500],
            metadata={"tenant_id": tenant, "category": category_name},
        )
        return self._save_entry(entry, tenant_id=tenant)

    def search_semantic(
        self,
        user_id: str,
        query: str,
        *,
        limit: int = 5,
        tenant_id: Optional[str] = None,
    ) -> List[MemoryEntry]:
        """语义检索：Milvus 可用时走向量库，否则本地「关键词 + 时间衰减」打分。"""
        tenant = self._tenant(tenant_id)
        if self._milvus_ready and not self._milvus_failed:
            hits = self._search_milvus(tenant_id=tenant, user_id=user_id, query=query, limit=limit)
            if hits:
                return hits
        return self.sqlite.search_entries(
            query,
            tenant_id=tenant,
            user_id=user_id,
            limit=limit,
        )

    def _search_milvus(
        self,
        *,
        tenant_id: str,
        user_id: str,
        query: str,
        limit: int,
        memory_type: Optional[MemoryType] = None,
        namespace: Optional[str] = None,
    ) -> List[MemoryEntry]:
        """Milvus 关键词检索（失败即永久降级 SQLite）。"""
        if self._milvus_client is None:
            return []
        safe_query = str(query or "").replace('"', " ").replace("'", " ").strip()[:200]
        if not safe_query:
            return []
        clauses = [f'user_id == "{user_id}"']
        if memory_type is not None:
            clauses.append(f'memory_type == "{memory_type.value}"')
        if namespace:
            clauses.append(f'namespace == "{namespace}"')
        expression = " and ".join(clauses) + f' and text like "%{safe_query}%"'
        try:
            rows = self._milvus_client.query(
                expr=expression,
                output_fields=["id", "user_id", "thread_id", "memory_type", "namespace", "text"],
                limit=max(1, int(limit)),
            )
        except Exception as exc:  # noqa: BLE001
            self._milvus_failed = True
            self._milvus_ready = False
            logger.warning("Milvus 检索失败，语义检索永久降级 SQLite：%s", exc)
            return []
        entries: List[MemoryEntry] = []
        for row in rows or []:
            entries.append(
                MemoryEntry(
                    id=str(row.get("id") or new_entry_id()),
                    content=str(row.get("text") or ""),
                    memory_type=MemoryType(row.get("memory_type") or MemoryType.SEMANTIC.value),
                    user_id=str(row.get("user_id") or user_id),
                    thread_id=row.get("thread_id") or None,
                    namespace=row.get("namespace") or None,
                    metadata={"tenant_id": tenant_id, "retrieval_source": "milvus"},
                )
            )
        return entries

    def save_task(
        self,
        user_id: str,
        task_type: str,
        task_data: Dict[str, Any],
        *,
        outcome: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> str:
        """写入一条情景记忆（历史任务与执行结果）。"""
        tenant = self._tenant(tenant_id)
        payload = {"task_type": task_type, "task_data": dict(task_data or {}), "outcome": outcome or ""}
        entry = MemoryEntry(
            id=new_entry_id(),
            content=payload,
            memory_type=MemoryType.EPISODIC,
            user_id=user_id,
            namespace=f"tasks/{task_type or 'general'}",
            summary=(outcome or json_dumps(task_data or {}))[:500],
            metadata={"tenant_id": tenant, "task_type": task_type},
        )
        return self._save_entry(entry, tenant_id=tenant)

    def get_task_history(
        self,
        user_id: str,
        *,
        task_type: Optional[str] = None,
        limit: int = 10,
        tenant_id: Optional[str] = None,
    ) -> List[MemoryEntry]:
        """读取历史任务（情景记忆），按时间倒序。"""
        tenant = self._tenant(tenant_id)
        namespace = f"tasks/{task_type}" if task_type else None
        if self.postgres is not None and self.postgres.available:
            entries = self.postgres.list_entries(
                tenant_id=tenant,
                user_id=user_id,
                memory_type=MemoryType.EPISODIC,
                namespace=namespace,
                limit=limit,
            )
            if entries:
                return entries
        return self.sqlite.list_entries(
            tenant_id=tenant,
            user_id=user_id,
            memory_type=MemoryType.EPISODIC,
            namespace=namespace,
            limit=limit,
        )

    def _save_entry(self, entry: MemoryEntry, *, tenant_id: str) -> str:
        """统一写入长期记忆条目：SQLite 必写，Milvus 尽力而为。"""
        if self.long_term_backend != "disabled" and self.postgres is not None and self.postgres.available:
            try:
                self.postgres.save_entry(entry, tenant_id=tenant_id)
            except Exception as exc:  # noqa: BLE001 - 外部后端失败不影响本地
                logger.warning("PostgreSQL 写入记忆条目失败，仅保留 SQLite：%s", exc)
        self.sqlite.save_entry(entry, tenant_id=tenant_id)
        self._index_milvus(entry, tenant_id=tenant_id)
        return entry.id

    def _index_milvus(self, entry: MemoryEntry, *, tenant_id: str) -> None:
        """把条目写入 Milvus（未启用 / 失败即跳过，只提示一次）。"""
        if not self._milvus_ready or self._milvus_failed or self._milvus_client is None:
            return
        text = entry.text()[:8000]
        if not text.strip():
            return
        try:
            self._milvus_client.insert(
                [
                    {
                        "id": entry.id[:64],
                        "user_id": str(entry.user_id or "")[:128],
                        "thread_id": str(entry.thread_id or "")[:128],
                        "memory_type": entry.memory_type.value,
                        "namespace": str(entry.namespace or "")[:256],
                        "text": text,
                    }
                ]
            )
            self._milvus_client.flush()
        except Exception as exc:  # noqa: BLE001
            self._milvus_failed = True
            self._milvus_ready = False
            logger.warning("Milvus 写入失败，语义检索永久降级 SQLite：%s", exc)

    # ------------------------------------------------------------------ 一轮对话落库
    def persist_turn(
        self,
        *,
        tenant_id: str,
        user_id: str,
        thread_id: str,
        query: str,
        answer: str,
        profile: Optional[Dict[str, Any]] = None,
    ) -> None:
        """持久化一轮问答：消息 + 画像 + 规则抽取的事实。"""
        tenant = self._tenant(tenant_id)
        try:
            self._append_message(
                tenant_id=tenant,
                user_id=user_id,
                thread_id=thread_id,
                role="user",
                content=str(query or ""),
            )
            self._append_message(
                tenant_id=tenant,
                user_id=user_id,
                thread_id=thread_id,
                role="assistant",
                content=str(answer or ""),
            )
        except Exception as exc:  # noqa: BLE001 - 记忆失败绝不影响回答返回
            logger.warning("写入对话消息失败：%s", exc)
        if profile:
            try:
                self.save_user_profile(user_id, profile, tenant_id=tenant, merge=True)
            except Exception as exc:  # noqa: BLE001
                logger.warning("更新考生画像失败：%s", exc)
        for namespace, fact in extract_fact_candidates(query):
            try:
                self.save_fact(
                    user_id,
                    fact,
                    category=namespace.split("/", 1)[-1],
                    tenant_id=tenant,
                    thread_id=thread_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("写入事实记忆失败：%s", exc)
        if self.config.save_conversation_task:
            try:
                self.save_task(
                    user_id,
                    "conversation",
                    {"query": query, "answer": answer},
                    outcome=str(query or "")[:200],
                    tenant_id=tenant,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("写入对话情景记忆失败：%s", exc)

    # ------------------------------------------------------------------ 消息附件
    @staticmethod
    def content_hash(content: str) -> str:
        return hashlib.sha256(str(content or "").encode("utf-8")).hexdigest()

    def save_message_artifact(
        self,
        *,
        content: str,
        payload: Dict[str, Any],
        user_id: str,
        thread_id: str,
        tenant_id: Optional[str] = None,
    ) -> None:
        """保存助手回答的附加数据（推荐卡片等），按内容哈希关联，供历史回放。"""
        try:
            self.sqlite.save_message_artifact(
                tenant_id=self._tenant(tenant_id),
                user_id=user_id,
                thread_id=thread_id,
                content_hash=self.content_hash(content),
                payload=payload,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入消息附件失败：%s", exc)

    def get_message_artifacts(
        self,
        *,
        user_id: str,
        thread_id: str,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """读取线程内全部消息附件：content_hash -> payload。"""
        try:
            return self.sqlite.get_message_artifacts(
                tenant_id=self._tenant(tenant_id), user_id=user_id, thread_id=thread_id
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取消息附件失败：%s", exc)
            return {}

    # ------------------------------------------------------------------ Prompt 注入
    def build_personalized_prompt_context(
        self,
        *,
        user_id: str,
        thread_id: str,
        query: str,
        tenant_id: Optional[str] = None,
        max_memories: int = 6,
    ) -> str:
        """拼装注入给 Agent 的个性化上下文文本块（无内容时返回空串）。

        组成（有则写、无则省略）：

        * ``## 考生画像``：JSON 化的关键字段（已剔除密钥类字段）
        * ``## 对话摘要``
        * ``## 最近对话``：最近 5 条，每条截断 200 字
        * ``## 相关记忆``：最多 `max_memories` 条，每条截断 160 字

        整体不超过 2500 字。
        """
        tenant = self._tenant(tenant_id)
        sections: List[str] = []

        profile = _scrub_sensitive(self.get_user_profile(user_id, tenant_id=tenant))
        if profile:
            sections.append("## 考生画像\n" + _truncate(json_dumps(profile), 700))

        summary = self.get_short_term_summary(thread_id, user_id=user_id, tenant_id=tenant)
        if summary.strip():
            sections.append("## 对话摘要\n" + _truncate(summary, 600))

        recent = self.get_short_term_messages(
            thread_id,
            user_id=user_id,
            tenant_id=tenant,
            last_n=RECENT_MESSAGE_COUNT,
            include_summary=False,
        )
        recent_lines: List[str] = []
        for message in recent:
            role = role_of_message(message)
            if role == "system":
                continue
            speaker = "考生" if role == "user" else "助手"
            text = _truncate(content_of_message(message), RECENT_MESSAGE_MAX_CHARS)
            if text:
                recent_lines.append(f"- {speaker}：{text}")
        if recent_lines:
            sections.append("## 最近对话\n" + "\n".join(recent_lines))

        memories = self._collect_memories(
            user_id=user_id,
            thread_id=thread_id,
            query=query,
            tenant_id=tenant,
            max_memories=max(0, int(max_memories)),
        )
        memory_lines: List[str] = []
        for entry in memories:
            text = _truncate(entry.display_text, MEMORY_SNIPPET_MAX_CHARS)
            if text:
                memory_lines.append(f"- {text}")
        if memory_lines:
            sections.append("## 相关记忆\n" + "\n".join(memory_lines))

        context = "\n\n".join(section for section in sections if section.strip())
        if not context:
            return ""
        if len(context) > CONTEXT_MAX_CHARS:
            context = context[:CONTEXT_MAX_CHARS].rstrip() + "\n…（记忆上下文已截断）"
        return context

    def _collect_memories(
        self,
        *,
        user_id: str,
        thread_id: str,
        query: str,
        tenant_id: str,
        max_memories: int,
    ) -> List[MemoryEntry]:
        """合并语义检索与情景记忆，按相关度去重排序后取前 N 条。"""
        if max_memories <= 0:
            return []
        query = str(query or "").strip()
        candidates: List[MemoryEntry] = []
        try:
            if query:
                candidates.extend(
                    self.search_semantic(user_id, query, limit=max_memories, tenant_id=tenant_id)
                )
            else:
                candidates.extend(
                    self.sqlite.list_entries(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        memory_type=MemoryType.SEMANTIC,
                        limit=max_memories,
                    )
                )
            candidates.extend(
                self.get_task_history(
                    user_id, limit=max(1, max_memories // 2), tenant_id=tenant_id
                )
            )
        except Exception as exc:  # noqa: BLE001 - 记忆检索失败不影响对话
            logger.warning("收集记忆失败，跳过相关记忆段：%s", exc)
            return []
        scored: List[Tuple[float, MemoryEntry]] = []
        seen: set[str] = set()
        for entry in candidates:
            if entry.id in seen:
                continue
            seen.add(entry.id)
            score = relevance_score(query, entry.display_text, entry.created_at, entry.access_count)
            if entry.memory_type == MemoryType.EPISODIC:
                score -= 0.05  # 情景记忆略降权，避免挤占事实类记忆
            scored.append((score, entry))
        scored.sort(key=lambda item: (item[0], item[1].created_at.timestamp()), reverse=True)
        picked = [entry for score, entry in scored if score > 0][:max_memories]
        return picked or [entry for _, entry in scored[:max_memories]]

    # ------------------------------------------------------------------ 统计与运维
    def get_memory_stats(self, user_id: Optional[str] = None) -> Dict[str, Any]:
        """汇总记忆体量与后端状态（不含任何密钥）。"""
        tenant = self.default_tenant_id
        stats: Dict[str, Any] = dict(
            self.sqlite.stats(tenant_id=tenant, user_id=user_id or None)
        )
        stats["backend"] = self.backend_info
        stats["long_term_backend_config"] = self.long_term_backend
        stats["short_term_backend_config"] = self.short_term_backend
        stats["summary_threshold"] = self.short_term_summary_threshold
        stats["max_messages"] = self.short_term_max_messages
        if self.postgres is not None and self.postgres.available:
            stats["postgres"] = self.postgres.stats(tenant_id=tenant, user_id=user_id or None)
        return stats

    def get_history(
        self,
        *,
        user_id: str,
        thread_id: str,
        tenant_id: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, str]]:
        """读取对话历史（时间正序），用于前端回放。

        以 SQLite 的完整镜像为准（它是唯一不会被裁剪 / 过期淘汰的历史日志）；
        Redis 键过期或 PostgreSQL 被裁剪后，历史仍然完整可读。
        """
        tenant = self._tenant(tenant_id)
        history = self.sqlite.get_history(
            tenant_id=tenant, user_id=user_id, thread_id=thread_id, limit=limit
        )
        active = self._active_short_store()
        if active is not None and len(history) < max(1, int(limit)):
            try:
                remote = active.get_history(
                    tenant_id=tenant, user_id=user_id, thread_id=thread_id, limit=limit
                )
            except Exception as exc:  # noqa: BLE001 - 外部后端失败不影响本地历史
                logger.warning("读取外部后端历史失败，仅返回 SQLite 镜像：%s", exc)
                return history
            if len(remote) > len(history):
                return remote
        return history

    def close(self) -> None:
        """释放所有后端连接（失败静默，可在服务关闭钩子中调用）。"""
        for store in (self.redis, self.postgres):
            if store is None:
                continue
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass
        self.redis = None
        self.postgres = None
        self._redis_ready = False
        self._postgres_ready = False
        if self._milvus_client is not None:
            try:
                from pymilvus import connections

                connections.disconnect("art_mentor_memory")
            except Exception:  # noqa: BLE001
                pass
        self._milvus_client = None
        self._milvus_ready = False
        try:
            self.sqlite.close()
        except Exception:  # noqa: BLE001
            pass


def build_memory_manager(config: AppConfig) -> Optional[MemoryManager]:
    """按配置构建记忆管理器。

    * `config.enable_memory` 为 False 时返回 None（调用方应跳过记忆相关逻辑）；
    * 任何初始化异常都只记一条 warning，并尽力返回一个降级可用的实例。
    """
    if not config.enable_memory:
        logger.info("enable_memory=false，跳过记忆子系统初始化")
        return None
    try:
        return MemoryManager(config)
    except Exception as exc:  # noqa: BLE001 - 初始化异常必须被兜住
        logger.warning("记忆管理器初始化失败，返回降级实例：%s", exc)
        try:
            degraded = MemoryManager.__new__(MemoryManager)
            degraded.config = config
            degraded.default_tenant_id = config.tenant_id or "default_tenant"
            degraded.default_user_id = config.user_id or "default_user"
            degraded.short_term_max_messages = max(2, int(config.short_term_max_messages or 30))
            degraded.short_term_summary_threshold = max(
                2, int(config.short_term_summary_threshold or 20)
            )
            degraded.summary_trigger_gap = max(
                2,
                min(
                    max(4, degraded.short_term_summary_threshold // 2),
                    max(
                        max(2, degraded.short_term_summary_threshold - degraded.short_term_max_messages) * 4,
                        degraded.short_term_max_messages // 2,
                    ),
                ),
            )
            degraded._summary_in_progress = False
            degraded.long_term_backend = "sqlite"
            degraded.short_term_backend = "sqlite"
            degraded.sqlite = SQLiteStore(config.sqlite_file)
            degraded.redis = None
            degraded.postgres = None
            degraded._redis_ready = False
            degraded._postgres_ready = False
            degraded._milvus_client = None
            degraded._milvus_ready = False
            degraded._milvus_failed = True
            degraded._summary_fn = _make_summary_fn(config)
            return degraded
        except Exception as fallback_exc:  # noqa: BLE001 - 连降级实例都建不出来
            logger.warning("记忆管理器降级实例创建失败，记忆功能整体停用：%s", fallback_exc)
            return None


__all__ = [
    "CONTEXT_MAX_CHARS",
    "MEMORY_TRIGGER_WORDS",
    "MemoryManager",
    "build_memory_manager",
    "extract_fact_candidates",
]
