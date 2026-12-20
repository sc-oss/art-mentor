"""路由规则回归用例（P2）：response_mode / 上下文继承 / 日常聊天平衡。

运行：
    .venv\\Scripts\\python.exe scripts\\eval_router.py

用例保存在 scripts/router_cases.json，覆盖：
否定推荐、只问政策、混合意图、指代追问、无上下文指代、日常聊天/情绪倾诉等。
规则无法确定时返回 clarify（由 intent 再调 LLM 分类器）；本脚本只看规则层结果。
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.agent.nodes import rule_route_decision  # noqa: E402

CASES_PATH = Path(__file__).with_name("router_cases.json")


def load_cases() -> list[dict]:
    data = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("router_cases.json 应为数组")
    return data


def main() -> int:
    cases = load_cases()
    failed = 0
    expected_dist: Counter[str] = Counter()
    actual_dist: Counter[str] = Counter()
    for case in cases:
        note = case.get("note", "")
        query = case.get("query", "")
        category = case.get("category", "")
        has_cards = bool(case.get("previous_has_recommendations", False))
        expected = case["expected"]
        decision = rule_route_decision(
            query,
            category,
            previous_has_recommendations=has_cards,
        )
        actual = decision["response_mode"]
        expected_dist[expected] += 1
        actual_dist[actual] += 1
        ok = actual == expected
        mark = "PASS" if ok else "FAIL"
        print(
            f"[{mark}] {note} | 期望={expected} 实际={actual} "
            f"| conf={decision['confidence']} source={decision['source']} "
            f"signals={decision['signals']} | {query}"
        )
        if not ok:
            failed += 1
    total = len(cases)
    print("=" * 100)
    print(f"路由回归：{total - failed}/{total} 通过（失败 {failed}）")
    print("期望分布：" + " ".join(f"{k}={v}" for k, v in sorted(expected_dist.items())))
    print("实际分布：" + " ".join(f"{k}={v}" for k, v in sorted(actual_dist.items())))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
