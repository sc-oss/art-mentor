"""从 hunan_scores.sqlite 计算 2026 年的分差 / 位次参考口径（不与参考年混算）。

规则（用户要求）：
  * 2026 是唯一「当前年」，`is_primary=1`；
  * 2024 / 2025 只作参考（`is_reference=1`），**禁止与 2026 混在同一次分差计算里**；
  * 本脚本设置 `reference_year` 输出里只放 2026 内部统计（如省份内同类别的梯度），
    如需跨年对照必须显式传 --cross-year 且输出中标记为「参考比对」。

用法：
    python scripts/analyze_hunan_scores.py --stats       # 2026 各类别统计
    python scripts/analyze_hunan_scores.py --bands       # 2026 分档
    python scripts/analyze_hunan_scores.py --school 湖南大学 --category 美术与设计类
"""

from __future__ import annotations

import argparse
import sqlite3
from collections import defaultdict
from pathlib import Path

DB = (Path(__file__).resolve().parents[1] / "data" / "hunan_scores.sqlite")


def connect():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def show_stats(conn):
    print("=== 2026 年（is_primary=1）各类别投档线统计 ===")
    rows = conn.execute(
        "SELECT batch, category, n_ok, min_score, max_score, avg_score, median_score "
        "FROM score_stats WHERE year=2026 ORDER BY batch, category"
    ).fetchall()
    print(f"{'批次':<8}{'类别':<22}{'有分':>6}{'最低':>8}{'最高':>8}{'均值':>8}{'中位':>8}")
    for r in rows:
        print(
            f"{r['batch']:<8}{r['category']:<22}{r['n_ok']:>6}"
            f"{r['min_score']:>8.1f}{r['max_score']:>8.1f}{r['avg_score']:>8.1f}{r['median_score']:>8.1f}"
        )


def show_bands(conn):
    """2026 年按分数段统计（仅 2026，参考年不参与）。"""
    print("=== 2026 年（is_primary=1）按分数段分布 ===")
    for batch in ("本科提前批", "高职专科批"):
        cats = [r[0] for r in conn.execute(
            "SELECT DISTINCT category FROM admission_scores WHERE year=2026 AND batch=? AND category IS NOT NULL ORDER BY category",
            (batch,),
        ).fetchall()]
        print(f"\n[{batch}]")
        for cat in cats:
            rows = conn.execute(
                "SELECT score FROM admission_scores WHERE year=2026 AND batch=? AND category=? AND score IS NOT NULL",
                (batch, cat),
            ).fetchall()
            scores = sorted(r["score"] for r in rows)
            if not scores:
                continue
            n = len(scores)
            print(f"  {cat:<22} n={n:<5} 最低={scores[0]:.1f} 中位={scores[n//2]:.1f} 最高={scores[-1]:.1f}")


def show_school(conn, school: str, category: str):
    print(f"=== {school} · {category}（按年分开，2026 主，参考年标注）===")
    for year in (2026, 2025, 2024):
        rows = conn.execute(
            "SELECT year,batch,school,group_no,group_name,score,status FROM admission_scores "
            "WHERE school LIKE ? AND category=? AND year=? ORDER BY score DESC",
            (f"%{school}%", category, year),
        ).fetchall()
        tag = "主年" if year == 2026 else "参考"
        print(f"\n  [{tag} {year}] 共 {len(rows)} 组")
        for r in rows[:12]:
            s = f"{r['score']:.1f}" if r["score"] is not None else "（生源不足）"
            print(f"    组{r['group_no']:<5} {s:>9}  {r['group_name'][:50]}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--bands", action="store_true")
    ap.add_argument("--school")
    ap.add_argument("--category")
    args = ap.parse_args()

    conn = connect()
    try:
        if args.school and args.category:
            show_school(conn, args.school, args.category)
        elif args.stats:
            show_stats(conn)
        elif args.bands:
            show_bands(conn)
        else:
            show_stats(conn)
            print()
            show_bands(conn)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
