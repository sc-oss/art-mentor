"""用 Windows 自带 OCR 扫描图片，判断哪些是「投档线表格」。

为什么这样做：
  * 本机没有 tesseract / pytesseract / easyocr，且不建议为一次甄别安装重型依赖；
  * Windows 10+ 自带 Windows.Media.Ocr（简体中文可用），通过 PowerShell + WinRT 调用即可；
  * 目的只是**分流**：把真正的表格图挑出来，把新闻配图/横幅剔除，避免后续 OCR 白跑。

用法：
    python scripts/ocr_probe_windows.py [--dir DIR] [--json OUT]

输出：控制台表格 + JSON（含每张图识别到的文字片段，便于后续提取）。
"""

from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
from pathlib import Path

# PowerShell 以 UTF-8 写入标准输出，避免中文乱码
PS_TEMPLATE = r'''
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Foundation, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]

function Await($op, $resultType) {
    $task = $asTaskGeneric.MakeGenericMethod($resultType).Invoke($null, @($op))
    $task.Wait(-1) | Out-Null
    return $task.Result
}

$lang = New-Object Windows.Globalization.Language 'zh-Hans-CN'
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
if ($null -eq $engine) { Write-Output '{"error":"engine unavailable"}'; exit 1 }

$files = @(Get-Content -LiteralPath '__LIST__' -Encoding UTF8 | ForEach-Object { [string]$_ })
$lines = New-Object System.Collections.ArrayList
foreach ($path in $files) {
    if (-not $path) { continue }
    try {
        $f = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
        $s = Await ($f.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $d = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($s)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $b = Await ($d.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $r = Await ($engine.RecognizeAsync($b)) ([Windows.Media.Ocr.OcrResult])
        $w = $d.PixelWidth
        $h = $d.PixelHeight
        $s.Dispose()
        $obj = New-Object psobject -Property @{ path = [string]$path; width = [int]$w; height = [int]$h; text = [string]$r.Text; error = '' }
    } catch {
        $msg = $_.Exception.Message
        $e = $_.Exception
        while ($e.InnerException) { $e = $e.InnerException; $msg = $msg + ' | ' + $e.Message }
        $obj = New-Object psobject -Property @{ path = [string]$path; width = 0; height = 0; text = ''; error = [string]$msg }
    }
    $null = $lines.Add($obj)
}
Write-Output ($lines | ConvertTo-Json -Depth 3 -Compress)
'''


def run_ocr(paths: list[Path]) -> list[dict]:
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as handle:
        handle.write("\n".join(str(p) for p in paths))
        list_path = handle.name

    script = PS_TEMPLATE.replace("__LIST__", list_path)
    with tempfile.NamedTemporaryFile("w", suffix=".ps1", delete=False, encoding="utf-8-sig") as handle:
        handle.write(script)
        script_path = handle.name

    completed = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script_path],
        capture_output=True,
        timeout=1800,
    )
    raw = completed.stdout.decode("utf-8", errors="replace").strip()
    if not raw:
        print(completed.stderr.decode("utf-8", errors="replace")[:2000], file=sys.stderr)
        raise RuntimeError("OCR 子进程没有输出")
    data = json.loads(raw)
    # PowerShell 的 ConvertTo-Json 在只有一个元素时会退化为对象而非数组
    if isinstance(data, dict):
        data = [data]
    return data


def classify(item: dict) -> dict:
    text = item.get("text") or ""
    scores = len(__import__("re").findall(r"\d{2,3}\.\d", text))
    has_group = bool(__import__("re").search(r"第\s*\d+\s*组", text))
    has_univ = bool(__import__("re").search(r"(大学|学院)", text))
    has_code = bool(__import__("re").search(r"\b\d{4}\b", text))
    is_table = (has_group or has_code) and has_univ and scores >= 5
    return {
        "file": Path(item["path"]).name,
        "width": item.get("width"),
        "height": item.get("height"),
        "chars": len(text),
        "scores": scores,
        "has_group": has_group,
        "has_univ": has_univ,
        "is_table": is_table,
        "sample": " ".join(text.split())[:100],
        "error": item.get("error", ""),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Windows 自带 OCR 分流图片")
    parser.add_argument("--dir", default=str(Path(__file__).resolve().parents[1] / "data" / "sources" / "hunan" / "images"))
    parser.add_argument("--json", default=str(Path(__file__).resolve().parents[1] / "data" / "sources" / "hunan" / "ocr_scan.json"))
    parser.add_argument("--save-text", default=str(Path(__file__).resolve().parents[1] / "data" / "sources" / "hunan" / "ocr_text"))
    args = parser.parse_args(argv)

    img_dir = Path(args.dir)
    paths = sorted(p for p in img_dir.glob("*") if p.suffix.lower() in {".png", ".jpg", ".jpeg"})
    if not paths:
        print(f"目录中没有图片: {img_dir}", file=sys.stderr)
        return 2
    print(f"扫描 {len(paths)} 张图片…")

    items = run_ocr(paths)
    rows = [classify(item) for item in items]

    header = f"{'文件':<34}{'宽':>6}{'高':>6}{'字数':>6}{'分数组':>7}  {'表格?':<6} 片段"
    print(header)
    print("-" * len(header))
    for row in rows:
        print(
            f"{row['file']:<34}{row['width'] or 0:>6}{row['height'] or 0:>6}{row['chars']:>6}"
            f"{row['scores']:>7}  {'YES' if row['is_table'] else '-':<6} {row['sample'][:40]}"
        )

    tables = [r for r in rows if r["is_table"]]
    noise = [r for r in rows if not r["is_table"]]
    print(f"\n判定为投档线表格: {len(tables)} 张")
    for r in tables:
        print(f"  OK   {r['file']}")
    print(f"判定为噪音/非表格: {len(noise)} 张")

    # 保存完整识别文本，后续可直接从表格图里抽行
    text_dir = Path(args.save_text)
    text_dir.mkdir(parents=True, exist_ok=True)
    by_file = {Path(item["path"]).name: item.get("text") or "" for item in items}
    for name, text in by_file.items():
        (text_dir / f"{Path(name).stem}.txt").write_text(text, encoding="utf-8")

    Path(args.json).write_text(
        json.dumps({"scanned": len(rows), "tables": tables, "noise": noise, "rows": rows}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n结果已保存: {args.json}")
    print(f"识别原文已保存: {text_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
