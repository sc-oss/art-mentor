"""湖南艺术类志愿填报 RAG 数据源 —— 批量下载器。

策略（基于实测）：
  * 能直接抓到 HTML 表格的（如 gaokao.com 的 2024 主表）→ 保存原始 HTML；
  * 表格以图片发布的（多数官方通报）→ 保存文章 HTML + 下载正文大图（后续 OCR）；
  * PDF 文件 → 原样保存；
  * 同时生成 manifest.json 记录来源、哈希、大小，便于后续追溯与去重。

用法：
    python download_hunan_sources.py [--out DIR] [--only KEY ...]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urljoin, urlparse

import httpx

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 认为不是正文配图的图片特征
IMG_SKIP = re.compile(
    r"(logo|icon|qr|avatar|banner|share|wechat|weibo|btn|blank|spacer|"
    r"\u767d\u5e95|phone|mobile|app|download|ewm)",
    re.I,
)

# --------------------------------------------------------------------------- #
# 数据源定义
# --------------------------------------------------------------------------- #
SOURCES: List[Dict[str, Any]] = [
    # ===== A 类：规则与政策 =====
    {
        "key": "A1_2026_art_policy_pdf",
        "kind": "pdf",
        "category": "A-policy",
        "url": "https://cms.jyt.hunan.gov.cn/zcms/contentcore/resource/download?ID=129614",
        "filename": "A1_湖南省2026年艺术类专业招生工作实施办法.pdf",
        "note": "2026 最新实施办法，15 页，核心规则来源",
    },
    {
        "key": "A2_2024_art_policy_pdf",
        "kind": "pdf",
        "category": "A-policy",
        "url": "https://swxy.csuft.edu.cn/zsw/zsxx/yslzs/zszc/202404/P020240425331728941120.pdf",
        "filename": "A2_湖南省2024年艺术类专业招生工作实施办法.pdf",
        "note": "2024 版，仅作历史对照（批次结构已变，不可直接引用）",
    },
    {
        "key": "A3_2024_exam_impl",
        "kind": "html",
        "category": "A-policy",
        "url": "http://jyt.hunan.gov.cn/sjyt/xxgk/tzgg/202405/t20240531_33317217.html",
        "filename": "A3_湖南省2024年普通高等学校招生工作实施办法.html",
        "note": "总规则：批次、志愿、投档、同分排序",
    },
    {
        "key": "A4_2024_score_lines",
        "kind": "html",
        "category": "A-policy",
        "url": "http://jyt.hunan.gov.cn/jyt/sjyt/hnsjyksy/web/ksyzkzx/202406/t20240624_33335274.html",
        "filename": "A4_湖南省2024年普通高校招生录取控制分数线.html",
        "note": "文化线 + 专业线",
    },
    {
        "key": "A5_2026_exam_qa",
        "kind": "html",
        "category": "A-policy",
        "url": "https://www.hneeb.cn/hnxxg/741/742/content_4676.html",
        "filename": "A5_湖南省2026年普通高校招生考试问答.html",
        "note": "80+ 问答，天然适合切块；该站 SSL 对部分客户端不友好，失败可走浏览器",
    },
    # ===== B 类：投档线数据 =====
    {
        "key": "B1_2024_benke_tiqian_html",
        "kind": "html",
        "category": "B-scores",
        "url": "http://www.gaokao.com/e/20240716/66967b1783104.shtml",
        "filename": "B1_2024本科提前批艺术类平行组第一次投档线.html",
        "note": "主数据：1873 行 x 15 列，HTML 表格可直接解析",
        "encoding": "gb18030",
    },
    {
        "key": "B2_2024_notorganized_html",
        "kind": "html",
        "category": "B-scores",
        "url": "http://m.555edu.com/news/detail/id/403590.html",
        "filename": "B2_2024本科批不组织专业统考的艺术类专业投档线.html",
        "note": "不组织专业统考的艺术类（如广编、艺史论）",
    },
    {
        "key": "B3_2024_zhuan_ke",
        "kind": "html+images",
        "category": "B-scores",
        "url": "https://www.xxcb.cn/details/2q8biSYgB66b8c5d68420173eb63703fb.html",
        "filename": "B3_2024高职专科批艺术类第一次投档线.html",
        "note": "专科批，表格为图片，需 OCR",
    },
    {
        "key": "B4_2025_first_toudang",
        "kind": "html+images",
        "category": "B-scores",
        "url": "http://news.hnjy.com.cn/content/646941/58/15124340.html",
        "filename": "B4_2025本科提前批艺术类平行组首次投档线.html",
        "note": "2025 首投，表格为图片（实测 0 个 HTML table），需 OCR",
    },
    {
        "key": "B5_2025_second_collect",
        "kind": "html+images",
        "category": "B-scores",
        "url": "https://www.hnedutv.com/content/14296065",
        "filename": "B5_2025本科提前批艺术类平行组第二次征集志愿投档线.html",
        "note": "2025 二次征集，图片",
    },
    {
        "key": "B6_2024_first_collect_cs",
        "kind": "html+images",
        "category": "B-scores",
        "url": "https://epaper.icswb.com/h/100104/20240718/880883.html",
        "filename": "B6_2024本科提前批艺术类平行组第一次征集志愿投档线.html",
        "note": "2024 第一次征集志愿",
    },
    {
        "key": "B7_2025_first_toudang_news",
        "kind": "html+images",
        "category": "B-scores",
        "url": "https://www.hnedutv.com/content/14296065",
        "filename": "B7_2025征集志愿投档线_湖南教育电视台.html",
        "note": "备用源",
    },
    # ===== C 类：院校级样例（示范批量采集）=====
    {
        "key": "C1_huse_2024_toudang",
        "kind": "html",
        "category": "C-college",
        "url": "https://zs.huse.edu.cn/info/1040/10911.htm",
        "filename": "C1_湖南科技学院2024湖南艺术类投档线.html",
        "note": "院校招生网样例：证明院校级数据可陆续采集",
    },
]


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_pdf(data: bytes) -> bool:
    return data[:5] == b"%PDF-"


def decode_html(data: bytes, hint: str | None) -> str:
    """尽量正确地解码中文页面。"""
    for enc in ([hint] if hint else []) + ["utf-8", "gb18030"]:
        try:
            text = data.decode(enc)
            if "\ufffd" not in text[:2000]:
                return text
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("gb18030", errors="replace")


def extract_body_images(html: str, base_url: str) -> List[str]:
    """抽取正文里的大图（排除 logo/icon/二维码等装饰图）。"""
    found: List[str] = []
    for raw in re.findall(r"<img[^>]+?src=[\"']([^\"']+)[\"']", html, re.I):
        if IMG_SKIP.search(raw):
            continue
        url = urljoin(base_url, raw.strip())
        if not url.startswith("http"):
            continue
        if url not in found:
            found.append(url)
    return found


def count_tables(html: str) -> int:
    return len(re.findall(r"(?i)<table[^>]*>", html))


# --------------------------------------------------------------------------- #
# 下载
# --------------------------------------------------------------------------- #
def download_source(client: httpx.Client, src: Dict[str, Any], out_dir: Path, img_dir: Path) -> Dict[str, Any]:
    record: Dict[str, Any] = {
        "key": src["key"],
        "category": src["category"],
        "url": src["url"],
        "note": src.get("note", ""),
        "status": "failed",
        "files": [],
        "images": [],
    }
    started = time.time()
    try:
        resp = client.get(src["url"])
    except Exception as exc:  # noqa: BLE001
        record["error"] = f"{type(exc).__name__}: {exc}"
        return record

    record["http_status"] = resp.status_code
    if resp.status_code != 200:
        record["error"] = f"HTTP {resp.status_code}"
        return record

    data = resp.content
    record["bytes"] = len(data)
    record["sha256"] = sha256_of(data)
    record["content_type"] = resp.headers.get("content-type", "")
    record["elapsed_ms"] = int((time.time() - started) * 1000)

    # --- PDF ---
    if src["kind"] == "pdf" or is_pdf(data):
        target = out_dir / src["filename"]
        target.write_bytes(data)
        record.update(status="ok", files=[target.name], file_kind="pdf")
        if not is_pdf(data):
            record["status"] = "warn"
            record["error"] = "期望 PDF 但内容不是 PDF"
        return record

    # --- HTML（可能是图片型）---
    html = decode_html(data, src.get("encoding"))
    target = out_dir / src["filename"]
    target.write_text(html, encoding="utf-8")
    record.update(status="ok", files=[target.name], file_kind="html")
    record["html_tables"] = count_tables(html)

    if src["kind"] in ("html+images", "html") and record["html_tables"] == 0:
        urls = extract_body_images(html, src["url"])
        saved: List[Dict[str, Any]] = []
        for idx, url in enumerate(urls[:25], start=1):
            try:
                ir = client.get(url)
                if ir.status_code != 200 or len(ir.content) < 20_000:
                    # 太小的多半是装饰图
                    continue
                ext = Path(urlparse(url).path).suffix.lower() or ".png"
                if ext not in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
                    ext = ".png"
                name = f"{src['key']}_img{idx:02d}{ext}"
                (img_dir / name).write_bytes(ir.content)
                saved.append({"file": f"images/{name}", "url": url, "bytes": len(ir.content)})
            except Exception as exc:  # noqa: BLE001
                saved.append({"url": url, "error": f"{type(exc).__name__}: {exc}"})
        record["images"] = saved
        record["image_count"] = len([s for s in saved if "file" in s])
        if record["image_count"] == 0:
            record["status"] = "warn"
            record["error"] = "无 HTML 表格，也未取到正文大图"

    return record


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="下载湖南艺术类志愿填报 RAG 数据源")
    parser.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "data" / "sources" / "hunan"))
    parser.add_argument("--only", nargs="*", default=None, help="只下载指定 key")
    args = parser.parse_args(argv)

    out_dir = Path(args.out)
    img_dir = out_dir / "images"
    out_dir.mkdir(parents=True, exist_ok=True)
    img_dir.mkdir(parents=True, exist_ok=True)

    targets = SOURCES if not args.only else [s for s in SOURCES if s["key"] in args.only]
    if not targets:
        print("没有匹配的数据源", file=sys.stderr)
        return 2

    manifest: List[Dict[str, Any]] = []
    print(f"目标目录: {out_dir}")
    print(f"待下载 {len(targets)} 个数据源\n")

    with httpx.Client(
        timeout=httpx.Timeout(60.0, connect=20.0),
        follow_redirects=True,
        headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"},
    ) as client:
        for src in targets:
            print(f"→ {src['key']}  {src['url'][:70]}")
            record = download_source(client, src, out_dir, img_dir)
            manifest.append(record)
            flag = {"ok": "OK  ", "warn": "WARN", "failed": "FAIL"}[record["status"]]
            detail = ""
            if record["status"] != "failed":
                detail = f"{record.get('bytes', 0):,}B"
                if "html_tables" in record:
                    detail += f" 表格={record['html_tables']}"
                if record.get("image_count"):
                    detail += f" 图片={record['image_count']}"
            if record.get("error"):
                detail += f"  ({record['error']})"
            print(f"   [{flag}] {detail}")

    meta = {
        "province": "湖南",
        "downloaded_at": datetime.now().isoformat(timespec="seconds"),
        "source_count": len(manifest),
        "ok": sum(1 for m in manifest if m["status"] == "ok"),
        "warn": sum(1 for m in manifest if m["status"] == "warn"),
        "failed": sum(1 for m in manifest if m["status"] == "failed"),
        "records": manifest,
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n结果: ok={meta['ok']} warn={meta['warn']} failed={meta['failed']}")
    print(f"清单: {manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
