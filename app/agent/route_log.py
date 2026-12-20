"""路由决策 JSONL 日志：供 scripts/aggregate_router_logs.py 聚合。"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Dict

ROOT_DIR = Path(__file__).resolve().parents[2]
ROUTER_LOG_PATH = ROOT_DIR / "logs" / "router_decisions.jsonl"
_LOCK = threading.Lock()


def append_route_decision(record: Dict[str, Any]) -> None:
    """追加一条 JSONL；写失败不影响主流程。"""
    try:
        ROUTER_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with _LOCK:
            with ROUTER_LOG_PATH.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
    except OSError:
        # 日志失败不能影响路由与回复
        return


__all__ = ["ROUTER_LOG_PATH", "append_route_decision"]
