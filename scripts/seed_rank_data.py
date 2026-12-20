"""灌入位次数据：湖南 2026 美术与设计类。

数据来源：
  * 官方统考 1 分段表（data/hunan_2026_art_tongkao_rank.json，来自湖南省教育考试院）；
  * 综合分 1 分段：湖南未公布 2026 年综合分一分段，按模拟分布生成（is_simulated=1），
    仅用于展示/参考，不应当当作官方录取位次。

用法：
    .venv\\Scripts\\python.exe scripts\\seed_rank_data.py
    .venv\\Scripts\\python.exe scripts\\seed_rank_data.py --db data/hunan_scores.sqlite
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_JSON = ROOT / "data" / "hunan_2026_art_tongkao_rank.json"
DEFAULT_DB = ROOT / "data" / "hunan_scores.sqlite"


def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def build_simulated_comprehensive_rows(
    *,
    total: int,
    mean: float = 292.0,
    sd: float = 22.0,
    lo: float = 120.0,
    hi: float = 420.0,
    step: float = 0.1,
) -> list[dict]:
    """按正态分布生成 综合分 -> 累计位次 的模拟表（降序，cumulative=累计人数）。"""
    rows: list[dict] = []
    prev_cum = 0
    n = int(round((hi - lo) / step))
    for i in range(n + 1):
        score = round(hi - i * step, 1)
        # 累计人数 = 分数 >= score 的考生数
        cum = int(round(total * (1.0 - _phi((score - step / 2.0 - mean) / sd))))
        cum = max(prev_cum, min(total, cum))
        count = cum - prev_cum
        rows.append({"score": score, "count": count, "cumulative": cum})
        prev_cum = cum
    if rows and rows[-1]["cumulative"] != total:
        rows[-1]["count"] += total - rows[-1]["cumulative"]
        rows[-1]["cumulative"] = total
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="灌入湖南 2026 美术与设计类位次数据")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="投档线数据库路径")
    parser.add_argument("--json", default=str(DEFAULT_JSON), help="官方统考一分段 JSON 路径")
    parser.add_argument("--total", type=int, default=0, help="模拟综合分总人数；0 表示用官方总人数")
    args = parser.parse_args(argv)

    payload = json.loads(Path(args.json).read_text(encoding="utf-8"))
    meta = payload.get("meta") or {}
    rows = payload.get("rows") or []
    province = str(meta.get("province") or "湖南")
    year = int(meta.get("year") or 2026)
    category = str(meta.get("category") or "美术与设计类")
    source_url = str(meta.get("source_url") or "")
    total = int(args.total or meta.get("total_candidates") or (rows[-1]["cumulative"] if rows else 0))
    if not rows or total <= 0:
        print("官方统考一分段为空，无法灌入")
        return 1

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"数据库不存在：{db_path}")
        return 1

    sim_rows = build_simulated_comprehensive_rows(total=total)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS score_rank (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                year        INTEGER NOT NULL,
                province    TEXT NOT NULL,
                category    TEXT NOT NULL,
                exam_type   TEXT NOT NULL,      -- province_exam | comprehensive
                score       REAL NOT NULL,
                count       INTEGER NOT NULL DEFAULT 0,
                cumulative  INTEGER NOT NULL DEFAULT 0,
                is_simulated INTEGER NOT NULL DEFAULT 0,
                source      TEXT NOT NULL DEFAULT '',
                UNIQUE(year, province, category, exam_type, score)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_score_rank_lookup "
            "ON score_rank(year, province, category, exam_type, score)"
        )
        conn.execute(
            "DELETE FROM score_rank WHERE year=? AND province=? AND category=?",
            (year, province, category),
        )
        conn.executemany(
            "INSERT INTO score_rank "
            "(year, province, category, exam_type, score, count, cumulative, is_simulated, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (year, province, category, "province_exam", float(r["score"]), int(r["count"]),
                 int(r["cumulative"]), 0, source_url)
                for r in rows
            ],
        )
        sim_source = (
            f"模拟分布（均值{292.0:g}，标准差{22.0:g}，总人数{total}）；"
            "湖南未公布 2026 综合分一分段，仅作参考"
        )
        conn.executemany(
            "INSERT INTO score_rank "
            "(year, province, category, exam_type, score, count, cumulative, is_simulated, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (year, province, category, "comprehensive", float(r["score"]), int(r["count"]),
                 int(r["cumulative"]), 1, sim_source)
                for r in sim_rows
            ],
        )
        meta_pairs = [
            ("rank_province_exam_source", source_url),
            ("rank_comprehensive_simulated", "1"),
            ("rank_comprehensive_total", str(total)),
            ("rank_comprehensive_params", json.dumps({"mean": 292.0, "sd": 22.0, "step": 0.1}, ensure_ascii=False)),
            ("rank_generated_at", datetime.now().isoformat(timespec="seconds")),
        ]
        for key, value in meta_pairs:
            try:
                conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", (key, value))
            except sqlite3.Error:
                pass
        conn.commit()
        print(
            f"完成：{province} {year} {category} 官方统考 {len(rows)} 行、"
            f"模拟综合分 {len(sim_rows)} 行（总人数 {total}），数据库 {db_path}"
        )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
