"""进程内 TTL 查询缓存。

用于复用同一条检索词在短时间内的 web / local 检索结果，避免重复请求网络或向量库。
只保存结果，不保存用户画像；键由查询词与检索参数哈希得到。
"""

from __future__ import annotations

import copy
import threading
import time
from typing import Any, Dict, Optional, Tuple


class TTLCache:
    """线程安全的简单 TTL 缓存（带容量上限）。"""

    def __init__(self, ttl_seconds: float = 1800.0, max_entries: int = 512) -> None:
        self._default_ttl = float(ttl_seconds)
        self._max_entries = max(1, int(max_entries))
        self._data: Dict[str, Tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[Any]:
        now = time.time()
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            expires_at, value = item
            if expires_at <= now:
                self._data.pop(key, None)
                return None
            return copy.deepcopy(value)

    def set(self, key: str, value: Any, *, ttl: Optional[float] = None) -> None:
        ttl_seconds = self._default_ttl if ttl is None else float(ttl)
        if ttl_seconds <= 0:
            return
        now = time.time()
        serialized = copy.deepcopy(value)
        with self._lock:
            if len(self._data) >= self._max_entries:
                expired = [k for k, (exp, _) in self._data.items() if exp <= now]
                for k in expired:
                    self._data.pop(k, None)
                if len(self._data) >= self._max_entries:
                    oldest = min(self._data, key=lambda k: self._data[k][0])
                    self._data.pop(oldest, None)
            self._data[key] = (now + ttl_seconds, serialized)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)
