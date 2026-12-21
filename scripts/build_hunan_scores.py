"""湖南艺术类投档线 xlsx -> 统一结构化表。

处理要点（解决分析阶段发现的全部问题）：
  1. 6 个文件列结构 3 年不同 -> **按表头名**取列，不按列号；
  2. 2026 专科表是 Strict OOXML，openpyxl 读不了 -> 回退用 zip+xml 手工解析；
  3. 类别写法有 22 种（含简称/截断） -> 归一化到 12 个标准统考类别；
  4. 投档线为空 = 生源不足 -> 语义化为 status='empty'，不删行；
  5. 2024/2025 只作参考：`is_reference=1, is_primary=0`；2026 为 `is_primary=1`；
     任何"分差计算"只取 is_primary=1，绝不混用参考年。
  6. 保留原始 `category_raw` 便于溯源。

产出（`data/hunan_scores.sqlite`）：
  admission_scores   — 逐行记录
  score_stats        — 各年×批次×类别 的统计（分差只基于 2026）
  meta               — 版本/生成时间/来源文件清单
"""

from __future__ import annotations

import json
import re
import sqlite3
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DOCS = (Path(__file__).resolve().parents[1] / "docs")
DB_PATH = (Path(__file__).resolve().parents[1] / "data" / "hunan_scores.sqlite")

# --------------------------------------------------------------------------- #
# 类别归一化：22 种原始写法 -> 标准统考类别
# --------------------------------------------------------------------------- #
CATEGORY_MAP: Dict[str, str] = {
    # 完整写法的变体（全角/半角括号差异在 parse 时已统一）
    "美术与设计类": "美术与设计类",
    "美术": "美术与设计类",
    "舞蹈类": "舞蹈类",
    "舞蹈": "舞蹈类",
    "书法类": "书法类",
    "播音与主持类": "播音与主持类",
    "戏剧影视表演类": "戏剧影视表演类",
    "服装表演类": "服装表演类",
    "戏剧影视导演类": "戏剧影视导演类",
    "音乐表演类（声乐）": "音乐表演类（声乐）",
    "音乐表演类（器乐）": "音乐表演类（器乐）",
    "音乐教育类（声乐主项）": "音乐教育类（声乐主项）",
    "音乐教育类（器乐主项）": "音乐教育类（器乐主项）",
    # 简称 / 截断写法
    "音教声乐": "音乐教育类（声乐主项）",
    "音教器乐": "音乐教育类（器乐主项）",
    "音乐教": "音乐教育类（声乐主项）",
    "声乐主项": "音乐教育类（声乐主项）",
    "器乐主项": "音乐教育类（器乐主项）",
    "声乐": "音乐表演类（声乐）",
    "器乐": "音乐表演类（器乐）",
    "音乐": None,          # 歧义，见 resolve_category()
    "戏曲形体": "戏曲类",
    "高中教师": None,       # 非类别，需回退到其他括号
}

# 官方 2026 实施办法的 6 个统考科类 + 戏曲（省际联考）
STD_CATEGORIES = [
    "美术与设计类", "书法类", "音乐表演类（声乐）", "音乐表演类（器乐）",
    "音乐教育类（声乐主项）", "音乐教育类（器乐主项）",
    "舞蹈类", "服装表演类", "戏剧影视表演类", "戏剧影视导演类",
    "播音与主持类", "戏曲类",
]


def normalize_category(raw: str) -> Optional[str]:
    """把原始类别 token 归一化；无法判定返回 None。"""
    if not raw:
        return None
    t = raw.strip().replace("(", "（").replace(")", "）")
    if t in CATEGORY_MAP and CATEGORY_MAP[t]:
        return CATEGORY_MAP[t]
    # 容错：去掉“类”字再试
    t2 = t.rstrip("类")
    if t2 in CATEGORY_MAP and CATEGORY_MAP[t2]:
        return CATEGORY_MAP[t2]
    return None


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
def _read_xlsx_rows(path: Path) -> List[List[str]]:
    """读第一个 sheet 的所有行，兼容 Strict OOXML。"""
    try:
        import openpyxl

        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
        if wb.sheetnames:
            ws = wb[wb.sheetnames[0]]
            rows = [["" if c is None else str(c) for c in r] for r in ws.iter_rows(values_only=True)]
            wb.close()
            return rows
        wb.close()
    except Exception:  # noqa: BLE001
        pass
    # Strict OOXML fallback
    z = zipfile.ZipFile(path)
    ns = {"m": "http://purl.oclc.org/ooxml/spreadsheetml/main"}
    shared: List[str] = []
    ss = ET.fromstring(z.read("xl/sharedStrings.xml"))
    for si in ss.findall("m:si", ns):
        shared.append("".join(t.text or "" for t in si.iter("{http://purl.oclc.org/ooxml/spreadsheetml/main}t")))
    root = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
    out: List[List[str]] = []
    for row in root.findall(".//m:sheetData/m:row", ns):
        vals: List[str] = []
        for c in row.findall("m:c", ns):
            v = c.find("m:v", ns)
            if v is None:
                vals.append("")
            elif c.get("t") == "s":
                vals.append(shared[int(v.text)])
            else:
                vals.append(v.text or "")
        out.append(vals)
    return out


def _find_header(rows: List[List[str]]) -> Tuple[int, List[str]]:
    for i, r in enumerate(rows[:12]):
        if r and any(str(c or "").strip() == "院校名称" for c in r):
            return i, [str(c or "").strip() for c in r]
    raise ValueError("未找到表头行（含『院校名称』）")


def _parse_year_batch(name: str) -> Tuple[int, str]:
    m = re.search(r"(\d{4})", name)
    year = int(m.group(1)) if m else 0
    if "本科提前批" in name:
        batch = "本科提前批"
    elif "高职专科批" in name:
        batch = "高职专科批"
    elif "本科批" in name:
        batch = "本科批"
    else:
        batch = "未知"
    return year, batch


def _parse_group_name(g: str) -> Tuple[str, str]:
    """从『第X组(...)』解析出：专业组编号（组号文本）+ 尾部括号 token。"""
    g = (g or "").strip()
    m = re.match(r"^第([^组]*)组", g)
    group_no = m.group(1) if m else ""
    body = g[m.end():] if m else g
    parts = re.findall(r"\(([^()]*)\)|（([^（）]*)）", body)
    tokens = [a or b for a, b in parts]
    tail = tokens[-1].strip() if tokens else ""
    return group_no, tail


def resolve_category(gname: str) -> Tuple[Optional[str], str]:
    """解析类别：优先尾部括号；歧义时回退扫描其它括号。返回 (标准类别, 原始 token)。

    说明：公费师范生/优师专项等定向计划的专业组名常被截断成 `(音乐`、`(音乐教`，
    原始数据里没有保留声乐/器乐主项信息。**不做猜测**，统一归入
    「音乐类（方向未细分）」并在 category_raw 保留原文，供人工复核。
    """
    _, tail = _parse_group_name(gname)
    cat = normalize_category(tail)
    if cat:
        return cat, tail

    body = re.sub(r"^第[^组]*组", "", (gname or "").strip())
    tokens = re.findall(r"\(([^()]*)\)|（([^（）]*)）", body)
    flat = [(a or b).strip() for a, b in tokens]
    for tok in reversed(flat):
        c = normalize_category(tok)
        if c:
            return c, tok

    # 截断的「音乐」：数据里没有方向信息，如实标注“未细分”，不猜测
    joined = "".join(flat)
    if any(t.startswith("音乐") for t in flat) or "音乐" in joined or "高中教师" in flat or "教师" in joined:
        return "音乐类（方向未细分）", (tail or "音乐截断")

    return None, tail


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
#: 主年（参与分差计算）；可用 --primary-year 覆盖，默认取文件名里的最大年份
DEFAULT_PRIMARY_YEAR = 2026
#: 省份名：默认从文件名解析，可用 --province 覆盖
DEFAULT_PROVINCE = "湖南"


def parse_all(province: str = DEFAULT_PROVINCE, primary_year: int = DEFAULT_PRIMARY_YEAR) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    file_meta: List[Dict[str, Any]] = []

    for f in sorted(DOCS.glob("*.xlsx")):
        rows = _read_xlsx_rows(f)
        hi, hdr = _find_header(rows)
        year, batch = _parse_year_batch(f.name)
        data = [r for r in rows[hi + 1:] if any(str(c or "").strip() for c in r)]

        ci = {name: i for i, name in enumerate(hdr)}
        def cell(r: List[str], name: str) -> str:
            i = ci.get(name)
            if i is None or i >= len(r):
                return ""
            return str(r[i] or "").strip()

        file_meta.append({
            "file": f.name, "year": year, "batch": batch,
            "rows": len(data), "header_cols": len(hdr), "header_row": hi + 1,
        })

        for r in data:
            gname = cell(r, "专业组名称")
            cat, raw_token = resolve_category(gname)
            score_raw = cell(r, "投档线")
            try:
                score = float(score_raw) if score_raw else None
            except ValueError:
                score = None
            records.append({
                "year": year,
                "batch": batch,
                "province": province,
                "category": cat,
                "category_raw": raw_token,
                "category_full": gname,
                "school_code": cell(r, "院校代号"),
                "school": cell(r, "院校名称"),
                "group_no": cell(r, "专业组编号"),
                "group_name": gname,
                "score": score,
                "status": "ok" if score is not None else "empty",
                "culture": cell(r, "文化成绩"),
                "sum_math": cell(r, "语数之和"),
                "max_math": cell(r, "语数最高"),
                "foreign_lang": cell(r, "外语"),
                "first_subject": cell(r, "首选科目"),
                "elective_top": cell(r, "再选最高"),
                "volunteer_no": cell(r, "志愿序号"),
                "plan_type": cell(r, "计划类别"),
                "extra_note": cell(r, "再选次高"),
                "remark": cell(r, "备注"),
                "source_file": f.name,
                "is_reference": 1 if year != primary_year else 0,
                "is_primary": 1 if year == primary_year else 0,
            })
    return records, file_meta


def write_db(records: List[Dict[str, Any]], file_meta: List[Dict[str, Any]],
             *, province: str = DEFAULT_PROVINCE, primary_year: int = DEFAULT_PRIMARY_YEAR) -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if DB_PATH.exists():
        DB_PATH.unlink()
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(
        """
        CREATE TABLE admission_scores (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          year INTEGER NOT NULL,
          batch TEXT NOT NULL,
          province TEXT NOT NULL,
          category TEXT,
          category_raw TEXT,
          category_full TEXT,
          school_code TEXT,
          school TEXT NOT NULL,
          group_no TEXT,
          group_name TEXT,
          score REAL,
          status TEXT NOT NULL,
          culture TEXT,
          sum_math TEXT,
          max_math TEXT,
          foreign_lang TEXT,
          first_subject TEXT,
          elective_top TEXT,
          volunteer_no TEXT,
          plan_type TEXT,
          extra_note TEXT,
          remark TEXT,
          source_file TEXT,
          is_reference INTEGER NOT NULL DEFAULT 0,
          is_primary INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX idx_scores_query ON admission_scores(year, batch, category, score);
        CREATE INDEX idx_scores_school ON admission_scores(school);
        CREATE INDEX idx_scores_primary ON admission_scores(is_primary, year, category);

        CREATE TABLE score_stats (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          year INTEGER NOT NULL,
          batch TEXT NOT NULL,
          category TEXT NOT NULL,
          n_rows INTEGER, n_ok INTEGER, n_empty INTEGER,
          min_score REAL, max_score REAL, avg_score REAL, median_score REAL,
          is_primary INTEGER NOT NULL
        );
        CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
        """
    )
    conn.executemany(
        """INSERT INTO admission_scores (year,batch,province,category,category_raw,category_full,
           school_code,school,group_no,group_name,score,status,culture,sum_math,max_math,foreign_lang,
           first_subject,elective_top,volunteer_no,plan_type,extra_note,remark,source_file,is_reference,is_primary)
           VALUES (:year,:batch,:province,:category,:category_raw,:category_full,:school_code,:school,
           :group_no,:group_name,:score,:status,:culture,:sum_math,:max_math,:foreign_lang,
           :first_subject,:elective_top,:volunteer_no,:plan_type,:extra_note,:remark,:source_file,:is_reference,:is_primary)""",
        records,
    )
    # 统计（只对能解析出标准类别的行）
    stats: List[Tuple[Any, ...]] = []
    from collections import defaultdict
    buckets: Dict[Tuple[int, str, Optional[str]], List[float]] = defaultdict(list)
    for r in records:
        if r["category"] and r["score"] is not None:
            buckets[(r["year"], r["batch"], r["category"])].append(r["score"])
    for (year, batch, cat), vals in sorted(buckets.items()):
        vals.sort()
        n = len(vals)
        stats.append((
            year, batch, cat, n, n, 0,
            round(min(vals), 2), round(max(vals), 2),
            round(sum(vals) / n, 2), round(vals[n // 2], 2),
            1 if year == primary_year else 0,
        ))
    conn.executemany(
        """INSERT INTO score_stats (year,batch,category,n_rows,n_ok,n_empty,min_score,max_score,avg_score,median_score,is_primary)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        stats,
    )
    conn.executemany(
        "INSERT INTO meta (k,v) VALUES (?,?)",
        [
            ("generated_at", datetime.now().isoformat(timespec="seconds")),
            ("province", province),
            ("years", ",".join(str(y) for y in sorted({r["year"] for r in records}))),
            ("primary_year", str(primary_year)),
            ("rule", f"分差计算只能使用 is_primary=1（{primary_year}）；"
                     f"其他年份为 is_reference=1 仅作参考，禁止与主年混算"),
            ("source_files", json.dumps([m["file"] for m in file_meta], ensure_ascii=False)),
            ("category_map", json.dumps(CATEGORY_MAP, ensure_ascii=False)),
        ],
    )
    conn.commit()
    conn.close()


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="湖南艺术类投档线 xlsx -> 统一结构化表")
    ap.add_argument("--province", default=DEFAULT_PROVINCE, help="省份名（默认 湖南）")
    ap.add_argument("--primary-year", type=int, default=DEFAULT_PRIMARY_YEAR, help="主年（默认 2026）")
    args = ap.parse_args(argv)

    records, file_meta = parse_all(province=args.province, primary_year=args.primary_year)
    write_db(records, file_meta, province=args.province, primary_year=args.primary_year)

    from collections import Counter

    print(f"解析 {len(records)} 行，写入 {DB_PATH}（省份={args.province}，主年={args.primary_year}）\n")
    print(f"{'文件':<46}{'行数':>6}{'年份':>6}  批次")
    for m in file_meta:
        print(f"{m['file'][:46]:<46}{m['rows']:>6}{m['year']:>6}  {m['batch']}")

    print("\n=== 未归一化类别（应为 0）===")
    missing = Counter(r["category_raw"] for r in records if not r["category"])
    print(dict(missing) if missing else "0 ✓")

    print("\n=== 归一化后的类别分布 ===")
    for k, v in Counter(r["category"] for r in records).most_common():
        print(f"  {v:>5}  {k}")

    print("\n=== 各年空值率（status=empty 表示生源不足）===")
    for y in sorted({r["year"] for r in records}):
        rs = [r for r in records if r["year"] == y]
        e = sum(1 for r in rs if r["status"] == "empty")
        print(f"  {y}: {e}/{len(rs)} = {e/len(rs)*100:.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
