"""记忆子系统的基础类型与抽象接口。

本模块只依赖标准库（在 langchain-core 可用时使用其真实的 `BaseMessage`），提供：

* `MemoryType`：记忆类型枚举（短期 / 语义 / 情景）；
* `MemoryEntry`：统一的记忆条目数据类，可安全地 `to_dict` / `from_dict`；
* `BaseMemory`：所有记忆后端的抽象基类；
* `role_of_message` / `build_message`：消息与 `user|assistant|system` 角色之间的互转。

说明：记忆存储层（SQLite / Redis / PostgreSQL）**只认角色字符串**，
不直接承载 LangChain 消息对象，这样存储层与框架解耦、可单测、可独立演进。
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Mapping, Optional, Sequence, Type, Union
from uuid import uuid4

# --------------------------------------------------------------------------- #
# 消息类型的兜底实现
#
# 正常情况下 langchain-core 一定存在；这里只是为了让记忆子系统在依赖尚未装好
# （例如只做语法/结构校验的环境）时仍能被导入，不至于 import 期直接炸掉。
# 结构上与 langchain-core 保持一致：`.content` + `.type`。
# --------------------------------------------------------------------------- #
class _SimpleMessage:
    """最小消息对象（仅在 langchain-core 不可用时作为后备）。"""

    type: str = "base"

    def __init__(self, content: Any = "", **kwargs: Any) -> None:
        self.content = content
        for key, value in kwargs.items():
            setattr(self, key, value)

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        return f"{type(self).__name__}(content={self.content!r})"


class _SimpleHumanMessage(_SimpleMessage):
    """后备的人类消息。"""

    type = "human"


class _SimpleAIMessage(_SimpleMessage):
    """后备的 AI 消息。"""

    type = "ai"


class _SimpleSystemMessage(_SimpleMessage):
    """后备的系统消息。"""

    type = "system"


def _load_langchain_messages() -> bool:
    """尝试加载 langchain-core 的真实消息类，成功返回 True。

    这是本模块唯一的第三方依赖；正常部署下必然存在，
    缺失时静默退回上面的后备实现，保证记忆子系统仍可导入与自检。
    """
    global BaseMessage, HumanMessage, AIMessage, SystemMessage  # noqa: PLW0603
    try:
        from langchain_core.messages import AIMessage as _AIMessage  # type: ignore[import-not-found]
        from langchain_core.messages import (  # type: ignore[import-not-found]
            BaseMessage as _BaseMessage,
        )
        from langchain_core.messages import (  # type: ignore[import-not-found]
            HumanMessage as _HumanMessage,
        )
        from langchain_core.messages import (  # type: ignore[import-not-found]
            SystemMessage as _SystemMessage,
        )
    except Exception:  # noqa: BLE001 - 依赖缺失时静默使用后备实现
        return False
    BaseMessage, HumanMessage = _BaseMessage, _HumanMessage
    AIMessage, SystemMessage = _AIMessage, _SystemMessage
    return True


BaseMessage: Any = _SimpleMessage
HumanMessage: Any = _SimpleHumanMessage
AIMessage: Any = _SimpleAIMessage
SystemMessage: Any = _SimpleSystemMessage

MESSAGES_AVAILABLE: bool = _load_langchain_messages()
"""langchain-core 是否可用（False 时使用上面的后备消息类）。"""


# --------------------------------------------------------------------------- #
# 枚举与数据类
# --------------------------------------------------------------------------- #
class MemoryType(Enum):
    """记忆类型枚举。"""

    SHORT_TERM = "short_term"  # 短期记忆：当前线程的对话上下文
    SEMANTIC = "semantic"  # 语义记忆：事实、偏好、考生画像
    EPISODIC = "episodic"  # 情景记忆：历史任务与执行结果


def memory_type_of(value: Union[str, "MemoryType", None]) -> MemoryType:
    """把字符串 / 枚举 / None 宽容地转成 `MemoryType`（无法识别时回退语义记忆）。"""
    if isinstance(value, MemoryType):
        return value
    if isinstance(value, str):
        try:
            return MemoryType(value.strip().lower())
        except ValueError:
            return MemoryType.SEMANTIC
    return MemoryType.SEMANTIC


def _parse_datetime(value: Any, default: Optional[datetime] = None) -> datetime:
    """解析 ISO 时间字符串；解析失败返回 default 或当前时间。"""
    fallback = default or datetime.now()
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip())
        except ValueError:
            return fallback
    return fallback


@dataclass
class MemoryEntry:
    """统一的记忆条目。

    存储层会把 `content` 归一化为字符串或字典后落库，
    `metadata` 用于承载 tenant_id / category / task_type 等辅助信息。
    """

    content: Union[str, Dict[str, Any]]
    memory_type: MemoryType = MemoryType.SEMANTIC
    user_id: Optional[str] = None
    thread_id: Optional[str] = None
    namespace: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    embedding: Optional[List[float]] = None
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)
    access_count: int = 0
    id: str = field(default_factory=lambda: str(uuid4()))

    # ------------------------------------------------------------------ 视图
    def text(self) -> str:
        """返回用于检索 / 展示的纯文本形式。"""
        if isinstance(self.content, dict):
            return json.dumps(self.content, ensure_ascii=False, default=str)
        return str(self.content or "")

    @property
    def display_text(self) -> str:
        """优先用 summary，其次用内容文本（供 Prompt 注入使用）。"""
        return (self.summary or "").strip() or self.text()

    # ------------------------------------------------------------------ 序列化
    def to_dict(self) -> Dict[str, Any]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "id": self.id,
            "content": self.content,
            "memory_type": self.memory_type.value,
            "user_id": self.user_id,
            "thread_id": self.thread_id,
            "namespace": self.namespace,
            "metadata": dict(self.metadata or {}),
            "summary": self.summary,
            "embedding": self.embedding,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "access_count": self.access_count,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MemoryEntry":
        """从字典还原（字段缺失时取合理默认值）。"""
        created_at = _parse_datetime(data.get("created_at"))
        return cls(
            id=str(data.get("id") or uuid4()),
            content=data.get("content", ""),
            memory_type=memory_type_of(data.get("memory_type")),
            user_id=data.get("user_id"),
            thread_id=data.get("thread_id"),
            namespace=data.get("namespace"),
            metadata=dict(data.get("metadata") or {}),
            summary=str(data.get("summary") or ""),
            embedding=list(data["embedding"]) if data.get("embedding") else None,
            created_at=created_at,
            updated_at=_parse_datetime(data.get("updated_at"), created_at),
            access_count=int(data.get("access_count") or 0),
        )


# --------------------------------------------------------------------------- #
# 抽象基类
# --------------------------------------------------------------------------- #
class BaseMemory(ABC):
    """记忆存储抽象基类。

    所有后端（SQLite / Redis / PostgreSQL / Milvus）都实现同一组方法，
    便于 `MemoryManager` 做统一降级编排。
    """

    def __init__(self, memory_type: MemoryType = MemoryType.SEMANTIC) -> None:
        self.memory_type: MemoryType = memory_type

    @abstractmethod
    def save(self, entry: MemoryEntry) -> str:
        """保存记忆条目并返回其 ID。"""

    @abstractmethod
    def get(self, memory_id: str) -> Optional[MemoryEntry]:
        """按 ID 获取记忆条目，不存在返回 None。"""

    @abstractmethod
    def search(
        self,
        query: str,
        *,
        user_id: Optional[str] = None,
        namespace: Optional[str] = None,
        limit: int = 5,
        **kwargs: Any,
    ) -> List[MemoryEntry]:
        """检索记忆条目，按相关度从高到低返回。"""

    @abstractmethod
    def delete(self, memory_id: str) -> bool:
        """删除指定记忆条目，返回是否删除成功。"""

    @abstractmethod
    def clear(self, *, user_id: Optional[str] = None, namespace: Optional[str] = None) -> int:
        """清空匹配条件的记忆，返回清除条数。"""

    @abstractmethod
    def list_namespaces(self, *, user_id: Optional[str] = None) -> List[str]:
        """列出所有命名空间。"""


# --------------------------------------------------------------------------- #
# 消息 <-> 角色 互转
# --------------------------------------------------------------------------- #
_ROLE_ALIASES: Dict[str, str] = {
    "human": "user",
    "user": "user",
    "ai": "assistant",
    "assistant": "assistant",
    "bot": "assistant",
    "system": "system",
    "tool": "system",
    "function": "system",
}


def role_of_message(message: Any) -> str:
    """把任意消息对象归一化为 `user` / `assistant` / `system`。"""
    if isinstance(message, HumanMessage):
        return "user"
    if isinstance(message, AIMessage):
        return "assistant"
    if isinstance(message, SystemMessage):
        return "system"
    raw = getattr(message, "type", None) or getattr(message, "role", None) or ""
    return _ROLE_ALIASES.get(str(raw).strip().lower(), "user")


def content_of_message(message: Any) -> str:
    """抽取消息的纯文本内容（兼容 content blocks 列表形式）。"""
    content = getattr(message, "content", message)
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text", "")))
            else:
                parts.append(str(item))
        return "".join(parts)
    if isinstance(content, dict):
        return str(content.get("text") or content)
    return str(content or "")


_MESSAGE_CLASSES: Dict[str, Any] = {
    "user": HumanMessage,
    "assistant": AIMessage,
    "system": SystemMessage,
}


def build_message(role: str, content: str) -> Any:
    """按角色字符串构造消息对象（未知角色按 user 处理）。"""
    normalized = _ROLE_ALIASES.get((role or "").strip().lower(), "user")
    cls: Type[Any] = _MESSAGE_CLASSES.get(normalized, HumanMessage)
    return cls(content=content)


def messages_to_roles(messages: Sequence[Any]) -> List[Dict[str, str]]:
    """把消息序列转成 `[{"role": ..., "content": ...}]`，便于落库。"""
    return [{"role": role_of_message(item), "content": content_of_message(item)} for item in messages]


__all__ = [
    "AIMessage",
    "BaseMemory",
    "BaseMessage",
    "HumanMessage",
    "MESSAGES_AVAILABLE",
    "MemoryEntry",
    "MemoryType",
    "SystemMessage",
    "build_message",
    "content_of_message",
    "memory_type_of",
    "messages_to_roles",
    "role_of_message",
]
