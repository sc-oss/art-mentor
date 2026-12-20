"""P0 路由规则回归用例：判断是否需要生成院校推荐。

运行：
    .venv\\Scripts\\python.exe scripts\\eval_router.py

覆盖否定推荐、只问政策、混合意图、默认保守（不推荐）等易错场景。
后续 P1 接入 LLM 分类器 / response_mode 后，本脚本可直接扩展为多标签评测。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.agent.nodes import rule_route_decision  # noqa: E402

# (说明, 查询, 意图分类, 期望 need_recommend)
CASES = [
    ("综合分折算", "湖南美术与设计类的综合分是怎么折算的？文化课和专业课各占多少？", "志愿填报", False),
    ("否定推荐", "不要推荐院校，只想知道综合分怎么算", "志愿填报", False),
    ("不用推荐", "不用推荐学校，只要规则", "志愿填报", False),
    ("别给卡片", "别给我卡片，我只讲政策", "志愿填报", False),
    ("不想看推荐", "我不想看推荐，只想了解折算公式", "志愿填报", False),
    ("只想知道折算", "只想知道湖南美术与设计类的综合分怎么折算", "志愿填报", False),
    ("转折后仍要推荐", "不要推荐保底，只推荐冲", "志愿填报", True),
    ("明确推荐", "帮我推荐湖南美术生能上的学校", "志愿填报", True),
    ("要冲稳保方案", "给我排一个冲稳保方案", "志愿填报", True),
    ("只给分数", "我是湖南美术生，统考235分、文化课480分", "志愿填报", True),
    ("院校条件咨询", "我想报考中国美术学院，需要什么条件？", "志愿填报", False),
    ("混合：折算+推荐", "综合分怎么算？顺便帮我推荐学校", "志愿填报", True),
    ("推荐但不要保底", "帮我推荐院校，但不要列保底", "志愿填报", True),
    ("平行志愿规则", "平行志愿的投档规则是什么？", "志愿填报", False),
    ("专业对比", "视觉传达设计和环境设计哪个好就业？", "志愿填报", False),
    ("帮我挑学校", "帮我挑几所学校", "志愿填报", True),
    ("能上什么学校", "我这个分数能上什么学校？", "志愿填报", True),
    ("能被录取吗", "我能被录取吗？", "志愿填报", False),
    ("能上本科吗", "能上本科吗？", "志愿填报", False),
    ("录取概率怎么算", "录取概率怎么算？", "志愿填报", False),
    ("按概率排序", "按录取概率排一下", "志愿填报", True),
    ("什么是保底", "什么是保底院校？", "志愿填报", False),
    ("保底院校有哪些", "保底院校有哪些？", "志愿填报", True),
    ("上一轮卡片的追问", "这些院校的学费大概多少？", "志愿填报", False),
    ("重排推荐", "帮我重排一下上面的推荐", "志愿填报", True),
    ("帮我挑学校2", "我是美术生，想学视觉传达设计，帮我挑学校", "志愿填报", True),
    ("非相关文本", "今天天气不错", "闲聊", False),
    ("看看折算", "我想看看湖南美术与设计类的综合分是怎么折算的", "志愿填报", False),
    ("不用排学校", "不用给我排学校，我只想了解规则", "志愿填报", False),
    ("政策类分类兜底", "艺考以后会怎么变化", "政策咨询", False),
]


def main() -> int:
    failed = 0
    for note, query, category, expected in CASES:
        decision = rule_route_decision(query, category)
        actual = bool(decision["need_recommend"])
        ok = actual == expected
        mark = "PASS" if ok else "FAIL"
        print(
            f"[{mark}] {note} | 期望={'推荐' if expected else '不推荐'} "
            f"实际={'推荐' if actual else '不推荐'} "
            f"| conf={decision['confidence']} signals={decision['signals']} | {query}"
        )
        if not ok:
            failed += 1
    total = len(CASES)
    print("=" * 78)
    print(f"路由规则回归：{total - failed}/{total} 通过（失败 {failed}）")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
