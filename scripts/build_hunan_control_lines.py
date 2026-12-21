"""湖南 2024-2026 艺术类录取控制分数线 → 结构化表 `score_lines`。

来源：湖南省教育考试院《湖南省 20XX 年普通高校招生录取控制分数线（二）》表格截图
（已归档在 data/sources/hunan/control_lines/）。

数据含义（重要）：
  * **区别投档线**：投档线是院校专业组的投档最低分（在 admission_scores 表）；
    控制线是全省统一的**资格线**，分「文化成绩控制线」「专业成绩控制线」两条，
    两条都过才有资格填报对应批次/类别。
  * 本科线只适用于「本科提前批**平行组**」（统考类专业）；
    **非平行组（校考）**由院校自定；戏曲类按省际联考工作协调小组规定执行。
  * 降分投档：本科提前批平行组与高职专科批生源不足时，可在**专业成绩降 6 分以内、
    文化成绩不降分**的范围内投档（且以考生填报的征集志愿为依据）。

表结构：
  score_lines(year, batch, category, culture_line, major_line, source)
  - batch: 本科提前批（平行组）| 高职专科批
  - category: 标准统考类别（与 admission_scores.category 一致）
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

DB_PATH = (Path(__file__).resolve().parents[1] / "data" / "hunan_scores.sqlite")

# --------------------------------------------------------------------------- #
# 从三张考试院表格截图逐项录入（2024 / 2025 / 2026）
# 列：文化控制线、专业控制线
# 注：表（导）演类在 2024/2025/2026 均拆为 服装表演 / 戏剧表演 / 戏剧影视导演 三个方向
# --------------------------------------------------------------------------- #
CONTROL_LINES: List[Dict[str, Any]] = [
    # ---- 2024 ----
    {"year": 2024, "batch": "本科提前批", "category": "音乐类", "culture": 316, "major": 249},
    {"year": 2024, "batch": "本科提前批", "category": "舞蹈类", "culture": 295, "major": 226},
    {"year": 2024, "batch": "本科提前批", "category": "表演类（服装表演）", "culture": 295, "major": 218},
    {"year": 2024, "batch": "本科提前批", "category": "表演类（戏剧表演）", "culture": 295, "major": 243},
    {"year": 2024, "batch": "本科提前批", "category": "表演类（戏剧影视导演）", "culture": 295, "major": 238},
    {"year": 2024, "batch": "本科提前批", "category": "播音与主持类", "culture": 422, "major": 179},
    {"year": 2024, "batch": "本科提前批", "category": "美术与设计类", "culture": 316, "major": 224},
    {"year": 2024, "batch": "本科提前批", "category": "书法类", "culture": 316, "major": 231},
    {"year": 2024, "batch": "高职专科批", "category": "全部艺术类", "culture": 160, "major": 155},
    # ---- 2025 ----
    {"year": 2025, "batch": "本科提前批", "category": "音乐类", "culture": 324, "major": 203},
    {"year": 2025, "batch": "本科提前批", "category": "舞蹈类", "culture": 303, "major": 225},
    {"year": 2025, "batch": "本科提前批", "category": "表演类（服装表演）", "culture": 303, "major": 220},
    {"year": 2025, "batch": "本科提前批", "category": "表演类（戏剧表演）", "culture": 303, "major": 240},
    {"year": 2025, "batch": "本科提前批", "category": "表演类（戏剧影视导演）", "culture": 303, "major": 239},
    {"year": 2025, "batch": "本科提前批", "category": "播音与主持类", "culture": 405, "major": 211},
    {"year": 2025, "batch": "本科提前批", "category": "美术与设计类", "culture": 324, "major": 218},
    {"year": 2025, "batch": "本科提前批", "category": "书法类", "culture": 324, "major": 230},
    {"year": 2025, "batch": "高职专科批", "category": "全部艺术类", "culture": 160, "major": 155},
    # ---- 2026 ----
    {"year": 2026, "batch": "本科提前批", "category": "音乐类", "culture": 320, "major": 209},
    {"year": 2026, "batch": "本科提前批", "category": "舞蹈类", "culture": 300, "major": 174},
    {"year": 2026, "batch": "本科提前批", "category": "表演类（服装表演）", "culture": 300, "major": 221},
    {"year": 2026, "batch": "本科提前批", "category": "表演类（戏剧表演）", "culture": 300, "major": 231},
    {"year": 2026, "batch": "本科提前批", "category": "表演类（戏剧影视导演）", "culture": 300, "major": 233},
    {"year": 2026, "batch": "本科提前批", "category": "播音与主持类", "culture": 400, "major": 189},
    {"year": 2026, "batch": "本科提前批", "category": "美术与设计类", "culture": 320, "major": 197},
    {"year": 2026, "batch": "本科提前批", "category": "书法类", "culture": 320, "major": 222},
    {"year": 2026, "batch": "高职专科批", "category": "全部艺术类", "culture": 160, "major": 155},
]

#: 控制线类别 → admission_scores 的标准类别（用于跨表 join 时对齐）
CONTROL_TO_STANDARD = {
    "音乐类": None,          # 音乐类在投档线里细分为 声乐/器乐/教育类，控制线只有大类
    "舞蹈类": "舞蹈类",
    "表演类（服装表演）": "表演类",
    "表演类（戏剧表演）": "表演类",
    "表演类（戏剧影视导演）": "表演类",
    "播音与主持类": "播音与主持类",
    "美术与设计类": "美术与设计类",
    "书法类": "书法类",
    "全部艺术类": None,
}

#: 各类别的说明性备注（官方表格注释）
NOTES = {
    "scope": "本科线适用于本科提前批平行组（统考类）专业；非平行组（校考）由院校自定；戏曲类按省际联考规定执行。",
    "downgrade": "生源不足时，本科提前批平行组与高职专科批可在专业成绩降 6 分以内、文化成绩不降分的范围内投档（以征集志愿为依据）。",
    "source": "湖南省教育考试院《湖南省 20XX 年普通高校招生录取控制分数线（二）》表格",
}


def build_score_lines(db_path: Path = DB_PATH) -> None:
    """把控制线写入 score_lines 表（幂等：先删后插）。"""
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS score_lines (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          year INTEGER NOT NULL,
          batch TEXT NOT NULL,
          category TEXT NOT NULL,
          culture_line INTEGER NOT NULL,
          major_line INTEGER NOT NULL,
          note TEXT DEFAULT '',
          source TEXT DEFAULT '',
          UNIQUE(year, batch, category)
        );
        CREATE INDEX IF NOT EXISTS idx_score_lines_lookup ON score_lines(year, batch, category);
        """
    )
    conn.execute("DELETE FROM score_lines")
    conn.executemany(
        "INSERT INTO score_lines (year, batch, category, culture_line, major_line, note, source) "
        "VALUES (:year, :batch, :category, :culture, :major, :note, :source)",
        [
            {
                **row,
                "note": NOTES["scope"] + " " + NOTES["downgrade"],
                "source": NOTES["source"],
            }
            for row in CONTROL_LINES
        ],
    )
    conn.commit()
    conn.close()
    print(f"score_lines: 写入 {len(CONTROL_LINES)} 行")


def check_eligibility(
    culture: float,
    major: float,
    *,
    year: int = 2026,
    category: str = "美术与设计类",
    batch: str = "本科提前批",
    db_path: Path = DB_PATH,
) -> Dict[str, Any]:
    """资格判断：文化、专业两条控制线都过，才有资格填报该批次。

    返回：
      {"eligible": bool, "year", "batch", "category",
       "culture_line", "major_line",
       "culture_ok": bool, "major_ok": bool,
       "culture_gap", "major_gap", "message": str}
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM score_lines WHERE year=? AND batch=? AND category=? LIMIT 1",
        (year, batch, category),
    ).fetchone()
    if row is None:
        # 类别可能是投档线里的细分名（如「音乐表演类（器乐）」），按大类回退
        fallback = category
        for key in ("音乐类", "舞蹈类", "美术与设计类", "书法类", "播音与主持类", "表演类"):
            if key in category:
                fallback = key
                break
        row = conn.execute(
            "SELECT * FROM score_lines WHERE year=? AND batch=? AND category=? LIMIT 1",
            (year, batch, fallback),
        ).fetchone()
    conn.close()

    if row is None:
        return {
            "eligible": None,
            "error": f"未找到 {year} 年 {batch}「{category}」的控制线",
            "year": year, "batch": batch, "category": category,
        }

    culture_ok = culture >= row["culture_line"]
    major_ok = major >= row["major_line"]
    return {
        "eligible": bool(culture_ok and major_ok),
        "year": year,
        "batch": row["batch"],
        "category": row["category"],
        "culture_line": row["culture_line"],
        "major_line": row["major_line"],
        "culture_ok": culture_ok,
        "major_ok": major_ok,
        "culture_gap": round(culture - row["culture_line"], 1),
        "major_gap": round(major - row["major_line"], 1),
        "message": (
            f"{year} 年 {batch}「{row['category']}」控制线：文化 {row['culture_line']} / 专业 {row['major_line']}；"
            f"你 文化 {culture}（{'过线' if culture_ok else '未过'}）/ 专业 {major}（{'过线' if major_ok else '未过'}）"
        ),
    }


def get_control_lines(year: int | None = None, db_path: Path = DB_PATH) -> List[Dict[str, Any]]:
    """查询控制线（可按年过滤）。"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    if year is None:
        rows = conn.execute("SELECT * FROM score_lines ORDER BY year, batch, category").fetchall()
    else:
        rows = conn.execute("SELECT * FROM score_lines WHERE year=? ORDER BY batch, category", (year,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def main() -> int:
    build_score_lines()
    print("\n=== 2026 控制线 ===")
    for r in get_control_lines(2026):
        if r["batch"] == "本科提前批":
            print(f"  {r['category']:<16} 文化 {r['culture_line']} / 专业 {r['major_line']}")
    print("\n=== 资格判断样例（2026 美术：文化 320 / 专业 197）===")
    print("  文化 300 专业 190 →", check_eligibility(300, 190)["message"])
    print("  文化 320 专业 197 →", check_eligibility(320, 197)["message"])
    print("  文化 350 专业 200 →", check_eligibility(350, 200)["message"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
