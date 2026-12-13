"""art-mentor 记忆子系统。

对外统一出口：

* `MemoryType` / `MemoryEntry` / `BaseMemory`：基础类型与抽象接口；
* `MemoryManager`：门面（短期 / 语义 / 情景记忆 + 用户画像）；
* `build_memory_manager`：按 `AppConfig` 构建（`enable_memory=False` 时返回 None）。

分层：

```
manager.py       门面：编排、降级、摘要、Prompt 注入
├─ backends.py   可选外部后端：Redis 短期 / PostgreSQL 长期（均容错）
└─ sqlite_store.py  本地兜底：单文件 SQLite（本机默认实际路径）
base.py          基础类型：MemoryType / MemoryEntry / BaseMemory / 消息角色互转
```

本机未启动 Redis / PostgreSQL / Milvus 时，`backend_info` 会得到::

    {"short_term": "sqlite", "long_term": "sqlite", "semantic": "sqlite", "available": True}
"""

from __future__ import annotations

from .base import BaseMemory, MemoryEntry, MemoryType
from .manager import MemoryManager, build_memory_manager

__all__ = [
    "BaseMemory",
    "MemoryEntry",
    "MemoryManager",
    "MemoryType",
    "build_memory_manager",
]
