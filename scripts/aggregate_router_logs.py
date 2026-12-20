"""聚合结构化路由日志 `router_decision {...}`。

用法：
    .venv\\Scripts\\python.exe scripts\\aggregate_router_logs.py --log .tmp\\backend.log
    .venv\\Scripts\\python.exe scripts\\aggregate_router_logs.py --log logs\\app.log --json

用于观察 response_mode 分布、规则/LLM/上下文来源、低置信度占比，以及
chitchat / recommend / consult 的平衡情况。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

_LOG_LINE_RE = re.compile(r"^\d{2}:\d{2}:\d{2}\s*\|")


def parse_records(log_path: Path) -> list[dict]:
    records: list[dict] = []
    if not log_path.exists():
        return records
    data = log_path.read_bytes()
    # Windows PowerShell 的 `>` 重定向可能是 UTF-16LE；兼容 UTF-16 BOM 与 UTF-8
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = data.decode("utf-16", errors="ignore")
    else:
        text = data.decode("utf-8", errors="ignore")

    lines = text.splitlines()
    # 优先按 JSONL 读取（logs/router_decisions.jsonl）
    first = next((line.strip() for line in lines if line.strip()), "")
    if log_path.suffix.lower() == ".jsonl" or first.startswith("{"):
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                records.append(payload)
        return records

    # 兼容文本日志（router_decision {...} 可能被控制台/重定向折行）
    marker = "router_decision "
    index = 0
    while index < len(lines):
        line = lines[index]
        marker_pos = line.find(marker)
        if marker_pos < 0:
            index += 1
            continue
        raw = line[marker_pos + len(marker):].strip()
        payload = None
        while True:
            try:
                payload = json.loads(raw)
                break
            except json.JSONDecodeError:
                index += 1
                if index >= len(lines):
                    break
                next_line = lines[index]
                if marker in next_line or _LOG_LINE_RE.match(next_line):
                    break
                raw += next_line
        if isinstance(payload, dict):
            records.append(payload)
        index += 1
    return records


def confidence_bucket(value: float) -> str:
    if value < 0.5:
        return "<0.5"
    if value < 0.8:
        return "0.5-0.8"
    if value < 0.9:
        return "0.8-0.9"
    return ">=0.9"


def build_report(records: list[dict]) -> dict:
    modes = Counter(str(r.get("response_mode") or "unknown") for r in records)
    sources = Counter(str(r.get("router_source") or "unknown") for r in records)
    categories = Counter(str(r.get("category") or "unknown") for r in records)
    buckets = Counter(confidence_bucket(float(r.get("router_confidence") or 0)) for r in records)
    signals: Counter[str] = Counter()
    for record in records:
        for signal in record.get("router_signals") or []:
            signals[str(signal)] += 1
    total = len(records)
    low = sum(1 for r in records if float(r.get("router_confidence") or 0) < 0.8)
    with_prev = sum(1 for r in records if r.get("previous_has_recommendations"))
    return {
        "total": total,
        "by_response_mode": dict(modes.most_common()),
        "by_router_source": dict(sources.most_common()),
        "by_category_top": dict(categories.most_common(10)),
        "confidence_buckets": dict(buckets),
        "low_confidence": low,
        "low_confidence_ratio": round(low / total, 4) if total else 0.0,
        "previous_has_recommendations": with_prev,
        "top_signals": dict(signals.most_common(15)),
        "balance": {
            "chitchat": modes.get("chitchat", 0),
            "recommend": modes.get("recommend", 0),
            "consult": modes.get("consult", 0),
            "followup": modes.get("followup", 0),
            "clarify": modes.get("clarify", 0),
        },
    }


def print_report(report: dict) -> None:
    print(f"router_decision 样本：{report['total']} 条")
    print("response_mode:", json.dumps(report["by_response_mode"], ensure_ascii=False))
    print("router_source:", json.dumps(report["by_router_source"], ensure_ascii=False))
    print(
        "low_confidence(<0.8):",
        f"{report['low_confidence']} ({report['low_confidence_ratio'] * 100:.1f}%)",
    )
    print("confidence_buckets:", json.dumps(report["confidence_buckets"], ensure_ascii=False))
    print("previous_has_recommendations:", report["previous_has_recommendations"])
    print("balance:", json.dumps(report["balance"], ensure_ascii=False))
    print("category_top:", json.dumps(report["by_category_top"], ensure_ascii=False))
    print("top_signals:", json.dumps(report["top_signals"], ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(description="聚合 router_decision 结构化日志")
    parser.add_argument(
        "--log",
        default=str(Path("logs") / "router_decisions.jsonl"),
        help="日志文件路径（默认 logs/router_decisions.jsonl；也支持 .tmp/backend.log 文本日志）",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    args = parser.parse_args()

    records = parse_records(Path(args.log))
    if not records:
        print(f"未找到 router_decision 日志：{args.log}")
        return 1
    report = build_report(records)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
