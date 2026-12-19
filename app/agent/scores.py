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
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

logger = logging.getLogger("art_mentor.scores")

#: 默认分差窗口（综合分 ± 分）—— 检索候选的范围（粗筛）
DEFAULT_TOLERANCE = 40.0
#: 「稳」档下界系数：投档线低于我 σ×0.4 以上 → 保
WEN_BAND_SIGMA_RATIO = 0.4
#: 「冲」档阈值系数：投档线高于我 σ×0.3 以上才算「冲」；
#: 比这更接近我的（0 ~ σ×0.3）仍算「稳」——避免「只高 0.2 分」被误判成冲。
CHONG_SIGMA_RATIO = 0.3
#: 每档返回条数（冲 / 稳 / 保）
DEFAULT_CHONG_LIMIT = 5
DEFAULT_WEN_LIMIT = 10
DEFAULT_BAO_LIMIT = 5

#: 平行组招生专业类别 → 典型专业（举例）。来源：湖南 2026 艺术类招生实施办法口径。
#: 这是**类别级**的典型专业，不是某院校专业组内实际招生的精确专业名单；
#: 推荐时用于替代「（见专业组）」占位符，给考生一个「这个组大致能学什么」的参考。
#: 戏曲类不进入平行组（走省际联考），仅在需要展示时兜底。
CATEGORY_MAJORS: Dict[str, str] = {
    "音乐表演类（声乐）": "音乐表演（声乐方向）、流行音乐",
    "音乐表演类（器乐）": "音乐表演（器乐方向）、钢琴 / 管弦 / 民乐演奏",
    "音乐教育类（声乐主项）": "音乐学（师范）、音乐教育",
    "音乐教育类（器乐主项）": "音乐学（师范）、音乐教育",
    "服装表演类": "表演（服装表演方向）",
    "戏剧影视表演类": "表演、音乐剧",
    "戏剧影视导演类": "戏剧影视导演",
    "舞蹈类": "舞蹈表演、舞蹈学、舞蹈编导、舞蹈教育、流行舞蹈",
    "播音与主持类": "播音与主持艺术",
    "美术与设计类": "美术学、绘画、雕塑、视觉传达设计、环境设计、产品设计、数字媒体艺术、服装与服饰设计等",
    "书法类": "书法学",
    "音乐类（方向未细分）": "音乐学（师范）、音乐教育",
    "戏曲类": "表演（戏曲表演）、音乐表演（戏曲音乐）、作曲（戏曲作曲）等（走省际联考，不进平行组）",
}


def _major_base_name(major: str) -> str:
    return re.split(r"[（(]", str(major or "").strip())[0].strip()


def majors_matching_category(
    preferred_majors: Optional[Sequence[Any]], category: Optional[str]
) -> List[str]:
    """返回与给定科类匹配的意向专业（按名称包含关系匹配）。"""
    text = CATEGORY_MAJORS.get(str(category or ""), "")
    matched: List[str] = []
    for raw in preferred_majors or []:
        major = str(raw or "").strip()
        if not major:
            continue
        base = _major_base_name(major)
        if major in text or (base and base in text):
            if major not in matched:
                matched.append(major)
    return matched


def major_display_for_category(
    preferred_majors: Optional[Sequence[Any]], category: Optional[str], *, max_items: int = 3
) -> str:
    """卡片上的专业文案：优先展示意向专业，否则回退到类别典型专业。"""
    matched = majors_matching_category(preferred_majors, category)
    if matched:
        return "、".join(matched[:max_items]) + "（意向）"
    return CATEGORY_MAJORS.get(str(category or ""), "（见专业组）")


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


def _category_stdev(
    conn: sqlite3.Connection,
    *,
    category: Optional[str],
    batch: Optional[str],
    province: Optional[str],
) -> Optional[float]:
    """算该类别（主年）投档线的总体标准差 σ，作为分档的动态尺度。

    只取主年（is_primary=1），与推荐逻辑一致；样本不足 2 时返回 None。
    """
    where = ["score IS NOT NULL", "is_primary = 1"]
    params: List[Any] = []
    if category:
        where.append("category = ?")
        params.append(category)
    if batch:
        where.append("batch = ?")
        params.append(batch)
    if province:
        where.append("province = ?")
        params.append(province)
    try:
        rows = conn.execute(
            f"SELECT score FROM admission_scores WHERE {' AND '.join(where)}", params
        ).fetchall()
    except sqlite3.Error:
        return None
    scores = [float(r["score"]) for r in rows if r["score"] is not None]
    n = len(scores)
    if n < 2:
        return None
    mean = sum(scores) / n
    variance = sum((x - mean) ** 2 for x in scores) / n  # 总体方差
    return variance ** 0.5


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
    chong_limit: int = DEFAULT_CHONG_LIMIT,
    wen_limit: int = DEFAULT_WEN_LIMIT,
    bao_limit: int = DEFAULT_BAO_LIMIT,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """按综合分查询可达的院校专业组，冲/稳/保三档各返回固定条数。

    分档规则（不对称 + σ 动态带宽）：
      * 冲：投档线 > 我 + σ×0.3（明显高于我，需要够一够）
      * 稳：我 - σ×0.4 ≤ 投档线 ≤ 我 + σ×0.3（与我接近）
      * 保：投档线 < 我 - σ×0.4（明显低于我，兜底）

    每档独立查询、独立排序、独立限制条数：
      * 冲档按投档线升序（最接近我的冲校在前）
      * 稳档按「离我分数最近」排序
      * 保档按投档线降序（最接近我的保校在前）

    返回结构：
      {"ok", "primary_year", "filters", "buckets": {"chong","wen","bao"},
       "counts": {"chong","wen","bao"}, "total", "sigma", "band", "chong_band", "error"}
    """
    path = db_path or _default_db_path()
    conn = _connect(path)
    if conn is None:
        return {"ok": False, "error": "投档线数据库不存在或无法打开",
                "buckets": {}, "counts": {}, "total": 0}

    try:
        primary_year = _query_primary_year(conn)
        sigma = _category_stdev(conn, category=category, batch=batch, province=province)
        if sigma:
            band = max(2.0, sigma * WEN_BAND_SIGMA_RATIO)       # 稳下界
            chong_band = max(2.0, sigma * CHONG_SIGMA_RATIO)    # 冲阈值（稳上界）
        else:
            band = max(2.0, tolerance * 0.2)
            chong_band = max(2.0, tolerance * 0.15)

        # 公共过滤条件（年份隔离 + 省份/类别/批次）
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
        base = " AND ".join(where)
        sel = (
            "SELECT year, batch, category, province, school, group_no, group_name, score, "
            "is_primary, is_reference FROM admission_scores WHERE "
        )

        def query_bucket(extra: str, extra_params: List[Any], order: str, limit: int) -> List[Dict[str, Any]]:
            sql = f"{sel}{base} AND {extra} ORDER BY {order} LIMIT ?"
            rows = conn.execute(sql, [*params, *extra_params, max(0, int(limit))]).fetchall()
            return [_row_to_dict(r) for r in rows]

        # 冲：投档线明显高于我，按升序（最接近我的冲校在前）
        chong = query_bucket("score > ?", [score + chong_band], "score ASC", chong_limit)
        # 稳：与我接近，按离我最近排序（分数是 float，内联进 ORDER BY 无注入风险）
        wen = query_bucket(
            "score >= ? AND score <= ?", [score - band, score + chong_band],
            f"ABS(score - {score:g}) ASC, score DESC", wen_limit,
        )
        # 保：投档线明显低于我，按降序（最接近我的保校在前）
        bao = query_bucket("score < ?", [score - band], "score DESC", bao_limit)

        return {
            "ok": True,
            "primary_year": primary_year,
            "filters": {
                "category": category, "batch": batch, "province": province,
                "tolerance": tolerance, "include_reference": include_reference,
                "chong_limit": chong_limit, "wen_limit": wen_limit, "bao_limit": bao_limit,
            },
            "buckets": {"chong": chong, "wen": wen, "bao": bao},
            "counts": {"chong": len(chong), "wen": len(wen), "bao": len(bao)},
            "total": len(chong) + len(wen) + len(bao),
            "sigma": round(sigma, 2) if sigma else None,
            "band": round(band, 2),
            "chong_band": round(chong_band, 2),
            "error": "",
        }
    finally:
        conn.close()


def lookup_score_rank(
    score: float,
    *,
    exam_type: str = "comprehensive",
    year: Optional[int] = None,
    province: Optional[str] = None,
    category: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """按分数查累计位次（score_rank 表）。

    `exam_type`：
      * `province_exam`：省级统考成绩一分段（官方）；
      * `comprehensive`：综合分一分段（当前为模拟，is_simulated=1）。

    返回 `{rank, score, ..., is_simulated}`；表不存在或无匹配返回 None。
    """
    try:
        target = float(score)
    except (TypeError, ValueError):
        return None
    path = db_path or _default_db_path()
    conn = _connect(path)
    if conn is None:
        return None
    try:
        if year is None:
            year = _query_primary_year(conn)
        if year is None:
            return None
        where = ["year = ?", "exam_type = ?", "score IS NOT NULL"]
        params: List[Any] = [int(year), str(exam_type)]
        if province:
            where.append("province = ?")
            params.append(str(province))
        if category:
            where.append("category = ?")
            params.append(str(category))
        clause = " AND ".join(where)
        select = (
            "SELECT year, province, category, exam_type, score, cumulative, is_simulated, source "
            "FROM score_rank WHERE "
        )
        row = conn.execute(
            f"{select}{clause} AND score <= ? ORDER BY score DESC LIMIT 1",
            [*params, target],
        ).fetchone()
        if row is None:
            # 低于表内最低分：取最低分对应的累计人数（总人数）
            row = conn.execute(
                f"{select}{clause} ORDER BY score ASC LIMIT 1",
                params,
            ).fetchone()
        if row is None:
            return None
        return {
            "ok": True,
            "rank": int(row["cumulative"]),
            "score": float(row["score"]),
            "year": int(row["year"]),
            "province": row["province"],
            "category": row["category"],
            "exam_type": row["exam_type"],
            "is_simulated": bool(row["is_simulated"]),
            "source": row["source"],
        }
    except sqlite3.Error as exc:
        logger.debug("读取位次表失败（可能尚未灌入位次数据）：%s", exc)
        return None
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


def get_control_lines(
    *, year: Optional[int] = None, batch: Optional[str] = None,
    category: Optional[str] = None, db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """查询录取控制分数线（score_lines 表）。

    控制线 = 全省统一的**资格线**（文化、专业两条），与投档线（院校专业组投档最低分）不同。
    本科线只适用于本科提前批**平行组**（统考类）；非平行组（校考）由院校自定。
    """
    p = db_path or _default_db_path()
    conn = _connect(p)
    if conn is None:
        return {"ok": False, "error": "投档线数据库不存在或无法打开", "items": []}
    try:
        where, params = [], []
        if year is not None:
            where.append("year = ?")
            params.append(year)
        if batch:
            where.append("batch = ?")
            params.append(batch)
        if category:
            where.append("category = ?")
            params.append(category)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        try:
            rows = conn.execute(
                f"SELECT year, batch, category, culture_line, major_line, note, source "
                f"FROM score_lines {clause} ORDER BY year, batch, category",
                params,
            ).fetchall()
        except sqlite3.Error as exc:
            return {"ok": False, "error": f"score_lines 表不存在或查询失败：{exc}", "items": []}
        return {"ok": True, "items": [dict(r) for r in rows]}
    finally:
        conn.close()


def check_eligibility(
    culture: float, major: float, *,
    year: Optional[int] = None, category: Optional[str] = None,
    batch: str = "本科提前批", db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """资格判断：文化、专业两条控制线都过，才有资格填报该批次。

    类别未精确命中时按大类回退（如「音乐表演类（器乐）」→「音乐类」）。
    """
    p = db_path or _default_db_path()
    conn = _connect(p)
    if conn is None:
        return {"ok": False, "error": "投档线数据库不存在或无法打开"}
    try:
        if year is None:
            year = _query_primary_year(conn)
        if year is None:
            return {"ok": False, "error": "无法确定主年"}
        row = None
        candidates: List[str] = []
        if category:
            candidates.append(category)
            # 类别可能是投档线里的细分名，回退到大类控制线
            # 注意：「音乐表演类（器乐）」不含字面串「音乐类」，要按关键字匹配
            if "音乐" in category:
                candidates.append("音乐类")
            if "舞蹈" in category:
                candidates.append("舞蹈类")
            if "美术" in category:
                candidates.append("美术与设计类")
            if "书法" in category:
                candidates.append("书法类")
            if "播音" in category:
                candidates.append("播音与主持类")
            if "表演" in category or "导演" in category:
                # 表演类控制线按三个方向分开：服装表演 / 戏剧表演 / 戏剧影视导演
                if "服装" in category:
                    candidates.append("表演类（服装表演）")
                if "导演" in category:
                    candidates.append("表演类（戏剧影视导演）")
                if "戏剧" in category and "导演" not in category:
                    candidates.append("表演类（戏剧表演）")
                candidates.extend(["表演类（戏剧表演）", "表演类（服装表演）", "表演类（戏剧影视导演）"])
        for cand in candidates:
            try:
                r = conn.execute(
                    "SELECT * FROM score_lines WHERE year=? AND batch=? AND category=? LIMIT 1",
                    (year, batch, cand),
                ).fetchone()
            except sqlite3.Error:
                return {"ok": False, "error": "score_lines 表不存在"}
            if r is not None:
                row = r
                break
        if row is None:
            return {
                "ok": False, "error": f"未找到 {year} 年 {batch}「{category or '未指定类别'}」的控制线",
                "year": year, "batch": batch, "category": category,
            }
        culture_ok = culture >= row["culture_line"]
        major_ok = major >= row["major_line"]
        return {
            "ok": True,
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
            "note": row["note"],
            "message": (
                f"{year} 年 {batch}「{row['category']}」控制线：文化 {row['culture_line']} / 专业 {row['major_line']}；"
                f"你 文化 {culture}（{'过线' if culture_ok else '未过'}）/ 专业 {major}（{'过线' if major_ok else '未过'}）"
            ),
        }
    finally:
        conn.close()


def _default_db_path() -> Path:
    from .config import AppConfig

    cfg = AppConfig.from_file()
    return cfg.resolve_path(cfg.scores_db_path)


__all__ = [
    "query_admission_scores",
    "lookup_score_rank",
    "majors_matching_category",
    "major_display_for_category",
    "get_score_stats",
    "get_control_lines",
    "check_eligibility",
    "list_provinces",
    "get_primary_year",
    "DEFAULT_TOLERANCE",
    "WEN_BAND_SIGMA_RATIO",
    "CHONG_SIGMA_RATIO",
    "DEFAULT_CHONG_LIMIT",
    "DEFAULT_WEN_LIMIT",
    "DEFAULT_BAO_LIMIT",
    "CATEGORY_MAJORS",
]
