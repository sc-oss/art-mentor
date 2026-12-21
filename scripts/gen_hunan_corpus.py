"""从 hunan_scores.sqlite 生成可灌入 RAG 的湖南投档线摘要文档（每类每年一篇）。

原则（沿用 xlsx-rag-plan 的双层方案）：
  * 数值算数交给结构化表（SQLite）；
  * RAG 只放「口径 / 分布 / 使用限制」，绝不把 6517 行逐条切块；
  * **2024/2025 只作参考**，文档里明确标注，不与 2026 混作分差依据。

产出：data/corpus_hunan/ 下的 md 文件（front-matter 带 year/batch/category）。
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import date
from pathlib import Path

DB = (Path(__file__).resolve().parents[1] / "data" / "hunan_scores.sqlite")
OUT = (Path(__file__).resolve().parents[1] / "data" / "corpus_hunan")

FORMULA = {
    "播音与主持类": "综合成绩 = 高考文化成绩（含政策性加分）+ 专业统考成绩",
    "default": "综合成绩 = 高考文化成绩（含政策性加分）×30% + 专业统考成绩×70%",
}


def batch_formula(cat: str) -> str:
    return FORMULA["播音与主持类"] if cat == "播音与主持类" else FORMULA["default"]


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM admission_scores WHERE score IS NOT NULL").fetchall()
    conn.close()

    buckets = defaultdict(list)
    for r in rows:
        buckets[(r["year"], r["batch"], r["category"])].append(r)

    total = 0
    for (year, batch, cat), rs in sorted(buckets.items()):
        tag = "主年" if year == 2026 else "参考"
        scores = sorted(float(r["score"]) for r in rs)
        n = len(scores)
        schools = {r["school"] for r in rs}
        # 分档（只在该年该类别内部比较，不跨年）
        high = [r for r in rs if float(r["score"]) >= scores[int(n * 0.75)]]
        low = [r for r in rs if float(r["score"]) <= scores[int(n * 0.25)]]
        top_schools = sorted({r["school"] for r in high})[:6]
        low_schools = sorted({r["school"] for r in low})[:6]

        doc_id = f"hn-{year}-{('bk' if '本科' in batch else 'zk')}-{cat}"
        doc_id = (doc_id.replace("（", "-").replace("）", "-").replace("/", "-"))
        fname = f"{doc_id}.md"
        body = f"""---
doc_id: {doc_id}
title: 湖南 {year} 年·{batch}·{cat} 投档线摘要（{tag}）
category: 数据参考
province: 湖南
year: {year}
batch: {batch}
art_category: {cat}
source_type: official
is_primary: {'true' if year == 2026 else 'false'}
updated_at: {date.today().isoformat()}
---

# 湖南 {year} 年·{batch}·{cat} 投档线摘要

## 数据口径
- 数据来源：湖南省教育考试院公布的 {batch} 第一次投档分数线
- 综合成绩公式：{batch_formula(cat)}
- 投档线为**投档最低分（同分排序项之后）**，不是录取最低分
- 「投档线为空」表示该院校专业组线上生源不足，本表已剔除，不要当作 0 分

## 分布特征（该年该类别内）
- 有投档线的院校专业组：{n} 个，覆盖院校 {len(schools)} 所
- 最低 {scores[0]:.1f} / 中位 {scores[n // 2]:.1f} / 最高 {scores[-1]:.1f} / 均值 {sum(scores) / n:.1f}

## 分数段院校（供冲稳保参考，仅同年同类可比）
| 档位 | 代表院校 |
| --- | --- |
| 高分段（前 25%） | {'、'.join(top_schools)} |
| 低分段（后 25%） | {'、'.join(low_schools)} |

## 使用限制
- {'2026 年为主年数据，可直接用于填报建议；' if year == 2026 else '**本年数据仅作参考**：不得与 2026 年数据混在同一次分差计算中；'}
- 「院校专业组」内部包含多个专业，共用此投档线；本表不含专业名
- 同校不同专业组投档线差异可能很大，禁止按院校聚合比较
- 分数只在该年该类别内部可比，跨年、跨类别均不可直接比较
"""
        (OUT / fname).write_text(body, encoding="utf-8")
        total += 1

    print(f"生成 {total} 篇摘要文档 -> {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
