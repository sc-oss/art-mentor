"""结构化投档线查询工具（当前数据：湖南 2024/2025/2026，架构上支持多省）。

这是「数值计算」通道，与 RAG 语义检索互补。

通用性设计（为后续扩省做准备）：
  * 不写死省份：默认取数据库 `meta` 表中的 `primary_year`；
  * 不写死年份：`is_primary` / `is_reference` 是*数据标记*，不是代码里写死 2026；
  * 查询前可先 `list_provinces()` / `get_primary_year()` 看库里有什么。

年份隔离（用户要求）：
  * **主年**（`is_primary=1`）默认参与分差/冲稳保计算；
  * 参考年（`is_reference=1`）**默认不参与**；
  * 只有调用方显式传 `include_reference=True` 才返回参考年，并明确标记。

核心函数：
    query_admission_scores(score, category=None, batch=None, province=None,
                           tolerance=..., include_reference=False, limit=...) -> dict
    get_score_stats(category, batch=None, year=None, province=None) -> dict
    list_provinces() -> [str, ...]
    get_primary_year() -> int | None
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("art_mentor.scores")

#: 默认分差窗口（综合分 ± 分）—— 用于把候选分成 冲 / 稳 / 保
DEFAULT_TOLERANCE = 40.0


def _connect(db_path: Path) -> Optional[sqlite3.Connection]:
    if db_path is None or not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as exc:  # pragma: no cover
        logger.warning("打开投档线数据库失败：%s", exc)
        return None


def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "year": row["year"],
        "batch": row["batch"],
        "category": row["category"],
        "school": row["school"],
        "group_no": row["group_no"],
        "group_name": row["group_name"],
        "score": row["score"],
        "province": row["province"],
        "is_primary": bool(row["is_primary"]),
        "is_reference": bool(row["is_reference"]),
    }


def _query_primary_year(conn: sqlite3.Connection) -> Optional[int]:
    try:
        row = conn.execute("SELECT v FROM meta WHERE k = 'primary_year'").fetchone()
        if row and row[0]:
            return int(row[0])
    except (sqlite3.Error, ValueError, TypeError):
        pass
    # 兜底：取库里最大的 is_primary=1 年份
    try:
        row = conn.execute(
            "SELECT MAX(year) FROM admission_scores WHERE is_primary = 1"
        ).fetchone()
        if row and row[0]:
            return int(row[0])
    except sqlite3.Error:
        pass
    return None


def list_provinces(*, db_path: Optional[Path] = None) -> List[str]:
    """列出库里存在的省份（用于多省扩展时判断数据覆盖）。"""
    conn = _connect(db_path or _default_db_path())
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT DISTINCT province FROM admission_scores WHERE province IS NOT NULL ORDER BY province"
        ).fetchall()
        return [str(r[0]) for r in rows if r[0]]
    finally:
        conn.close()


def get_primary_year(*, db_path: Optional[Path] = None) -> Optional[int]:
    """返回库里的主年（从 meta 表读，不写死 2026）。"""
    conn = _connect(db_path or _default_db_path())
    if conn is None:
        return None
    try:
        return _query_primary_year(conn)
    finally:
        conn.close()


def query_admission_scores(
    score: float,
    *,
    category: Optional[str] = None,
    batch: Optional[str] = None,
    province: Optional[str] = None,
    tolerance: float = DEFAULT_TOLERANCE,
    include_reference: bool = False,
    limit: int = 200,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """按综合分查询可达的院校专业组。

    `province` 为空时表示不限省份（多省数据下扫描全部）；
    返回的三档都带 `year` / `province` 字段，调用方可自行按年/省归并。

    返回结构：
      {"ok": bool, "primary_year": int, "filters": {...},
       "buckets": {"chong": [...], "wen": [...], "bao": [...]},
       "total": n, "truncated": bool, "error": ""}
    """
    path = db_path or _default_db_path()
    conn = _connect(path)
    if conn is None:
        return {"ok": False, "error": "投档线数据库不存在或无法打开", "buckets": {}, "total": 0}

    try:
        primary_year = _query_primary_year(conn)
        where = ["score IS NOT NULL"]
        params: List[Any] = []
        if province:
            where.append("province = ?")
            params.append(province)
        if not include_reference:
            where.append("is_primary = 1")  # ★ 默认只查主年（数据标记，不写死年份）
        if category:
            where.append("category = ?")
            params.append(category)
        if batch:
            where.append("batch = ?")
            params.append(batch)
        lo, hi = score - tolerance, score + tolerance
        where.append("score BETWEEN ? AND ?")
        params.extend([lo, hi])

        sql = (
            "SELECT year, batch, category, province, school, group_no, group_name, score, "
            "is_primary, is_reference "
            f"FROM admission_scores WHERE {' AND '.join(where)} "
            "ORDER BY ABS(score - ?) ASC, score DESC LIMIT ?"
        )
        params.extend([score, limit])
        rows = conn.execute(sql, params).fetchall()

        chong, wen, bao = [], [], []
        band = max(2.0, tolerance * 0.2)  # 「稳」带：与我的分数接近的范围
        for r in rows:
            d = _row_to_dict(r)
            diff = float(r["score"]) - score  # 正 = 高于我
            if diff > band:
                chong.append(d)       # 录取线明显高于我 → 冲
            elif diff >= -band:
                wen.append(d)         # 与我接近 → 稳
            else:
                bao.append(d)         # 明显低于我 → 保

        return {
            "ok": True,
            "primary_year": primary_year,
            "filters": {
                "category": category, "batch": batch, "province": province,
                "tolerance": tolerance, "include_reference": include_reference,
            },
            "buckets": {"chong": chong, "wen": wen, "bao": bao},
            "total": len(rows),
            "truncated": len(rows) >= limit,
            "error": "",
        }
    finally:
        conn.close()


def get_score_stats(
    *, category: Optional[str] = None, batch: Optional[str] = None,
    year: Optional[int] = None, province: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """读取某年某类别的投档线统计（只读 score_stats 表，不做跨年混合）。"""
    path = db_path or _default_db_path()
    conn = _connect(path)
    if conn is None:
        return {"ok": False, "error": "投档线数据库不存在或无法打开"}
    try:
        if year is None:
            year = _query_primary_year(conn)
        where = []
        params: List[Any] = []
        if year is not None:
            where.append("year = ?")
            params.append(year)
        if batch:
            where.append("batch = ?")
            params.append(batch)
        if category:
            where.append("category = ?")
            params.append(category)
        if province:
            # score_stats 表没存 province 字段；用 join 过滤时退回 admission_scores 统计
            where.append("category IN (SELECT DISTINCT category FROM admission_scores WHERE province = ?)")
            params.append(province)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        rows = conn.execute(
            "SELECT year, batch, category, n_ok, min_score, max_score, avg_score, median_score, is_primary "
            f"FROM score_stats {clause} ORDER BY year, batch, category",
            params,
        ).fetchall()
        return {"ok": True, "year": year, "items": [dict(r) for r in rows]}
    finally:
        conn.close()


def _default_db_path() -> Path:
    from .config import AppConfig

    cfg = AppConfig.from_file()
    return cfg.resolve_path(cfg.scores_db_path)


__all__ = [
    "query_admission_scores",
    "get_score_stats",
    "list_provinces",
    "get_primary_year",
    "DEFAULT_TOLERANCE",
]
