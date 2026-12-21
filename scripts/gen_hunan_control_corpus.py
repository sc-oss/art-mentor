"""把录取控制分数线也生成成 RAG 摘要文档（每年一篇），便于模型在检索时看到。

与 gen_hunan_corpus.py（投档线摘要）互补：
  * 投档线摘要回答「某个院校专业组多少分」；
  * 控制线摘要回答「有没有资格填这个批次 / 这条线是多少」。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

DB = (Path(__file__).resolve().parents[1] / "data" / "hunan_scores.sqlite")
OUT = (Path(__file__).resolve().parents[1] / "data" / "corpus_hunan")

FORMULA_NOTE = (
    "综合成绩公式：音乐/舞蹈/表(导)演/美术与设计/书法/戏曲(专科) = 文化成绩×30% + 专业统考成绩×70%；"
    "播音与主持类 = 文化成绩 + 专业统考成绩。"
)


def main() -> int:
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    years = [r[0] for r in conn.execute("SELECT DISTINCT year FROM score_lines ORDER BY year")]
    for year in years:
        rows = conn.execute(
            "SELECT batch, category, culture_line, major_line, note FROM score_lines WHERE year=? ORDER BY batch, category",
            (year,),
        ).fetchall()
        is_primary = year == 2026
        tag = "主年" if is_primary else "参考年"
        lines = [f"# 湖南 {year} 年艺术类录取控制分数线（{tag}）", ""]
        lines += [
            "## 数据口径",
            f"- 来源：湖南省教育考试院《湖南省 {year} 年普通高校招生录取控制分数线（二）》",
            "- 控制线 = **资格线**（文化成绩、专业成绩两条都要过），不是投档线；",
            "  投档线是院校专业组的投档最低分（另见对应年度投档线摘要）。",
            f"- {FORMULA_NOTE}",
            "",
            "## 本科提前批平行组",
            "| 类别 | 文化成绩控制线 | 专业成绩控制线 |",
            "| --- | --- | --- |",
        ]
        for r in rows:
            if r["batch"] == "本科提前批":
                lines.append(f"| {r['category']} | {r['culture_line']} | {r['major_line']} |")
        zk = next((r for r in rows if r["batch"] == "高职专科批"), None)
        if zk:
            lines += ["", "## 高职专科批", f"- 文化 {zk['culture_line']} / 专业 {zk['major_line']}（全部艺术类统一）"]
        lines += [
            "",
            "## 说明",
            "- 本科线适用于**本科提前批平行组**（统考类）；**非平行组（校考）**由院校自行划定；",
            "  戏曲类按全国普通高校戏曲类专业招生省际联考工作协调小组规定执行。",
            "- 生源不足时可降分投档：专业成绩最多降 6 分、文化成绩不降，且以**征集志愿**为依据。",
            "- 两条控制线都过才有资格填报；过了控制线也不一定投得出去（还取决于综合分与投档线）。",
            "",
        ]
        body = f"""---
doc_id: hn-{year}-control-lines
title: 湖南 {year} 年艺术类录取控制分数线（{tag}）
category: 数据参考
province: 湖南
year: {year}
doc_type: control_lines
source_type: official
is_primary: {'true' if is_primary else 'false'}
---

""" + "\n".join(lines)
        fn = OUT / f"hn-{year}-control-lines.md"
        fn.write_text(body, encoding="utf-8")
        print(f"  写入 {fn.name}")
    conn.close()
    print("完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
