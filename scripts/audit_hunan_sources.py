"""核对每份已下载 HTML 的真实信息量：正文文字 + HTML 表格行数。

目的：判断哪些文件是「干货」，哪些只是新闻提要/空壳。
只看已下载的本地文件，不再联网。
"""

import re
from pathlib import Path

BASE = (Path(__file__).resolve().parents[1] / "data" / "sources" / "hunan")


def strip_tags(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|noscript).*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    text = text.replace("&nbsp;", " ").replace("&#160;", " ")
    text = re.sub(r"&[a-z]+;", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def count_table_rows(html: str) -> int:
    return len(re.findall(r"(?is)<tr[^>]*>", html))


print(f"{'文件':<52}{'字节':>10}{'正文汉字':>9}{'表格行':>8}  判定")
print("-" * 100)

rows = []
for p in sorted(BASE.iterdir()):
    if p.suffix.lower() not in {".html", ".txt"}:
        continue
    raw = p.read_text(encoding="utf-8", errors="replace")
    if p.suffix.lower() == ".txt":
        text = re.sub(r"\s+", " ", raw)
        table_rows = 0
    else:
        text = strip_tags(raw)
        table_rows = count_table_rows(raw)
    han = len(re.findall(r"[\u4e00-\u9fff]", text))
    # 判定：正文汉字多 或 表格行多 = 有干货
    if table_rows >= 100:
        verdict = "★ 表格数据充足"
    elif han >= 3000:
        verdict = "★ 正文充足（规则/问答）"
    elif han >= 800:
        verdict = "△ 内容较少"
    else:
        verdict = "✗ 几乎是空壳"
    rows.append((p.name, len(raw.encode("utf-8")), han, table_rows, verdict))
    print(f"{p.name:<52}{len(raw.encode('utf-8')):>10,}{han:>9}{table_rows:>8}  {verdict}")

print()
good = [r for r in rows if r[4].startswith("★")]
bad = [r for r in rows if r[4].startswith("✗")]
print(f"有实质内容: {len(good)} 份 → " + " / ".join(r[0] for r in good))
print(f"空壳/提要: {len(bad)} 份 → " + " / ".join(r[0] for r in bad))
