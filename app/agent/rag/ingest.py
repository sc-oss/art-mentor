"""本地知识库灌库 CLI。

用法（在项目根目录执行）：

    # 灌入默认语料目录 data/corpus（增量，重复灌入会追加）
    .venv\\Scripts\\python.exe -m app.agent.rag.ingest

    # 指定目录 / 文件
    .venv\\Scripts\\python.exe -m app.agent.rag.ingest --path data/corpus --path D:\\资料\\艺考政策.md

    # 先清空再重建（推荐在语料更新后使用）
    .venv\\Scripts\\python.exe -m app.agent.rag.ingest --rebuild

    # 只查看当前库状态
    .venv\\Scripts\\python.exe -m app.agent.rag.ingest --stats
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

# 允许 `python app/agent/rag/ingest.py` 直接运行
if __package__ in (None, ""):  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from app.agent.config import AppConfig  # noqa: E402
from app.agent.rag.core import RAGSystem  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="art-mentor 本地知识库灌库工具")
    parser.add_argument(
        "--path",
        action="append",
        default=None,
        help="要灌入的文件或目录，可重复；默认使用 config.json 的 rag_corpus_dir",
    )
    parser.add_argument("--rebuild", action="store_true", help="灌入前清空现有分块")
    parser.add_argument("--stats", action="store_true", help="只打印库状态，不灌入")
    parser.add_argument("--search", default=None, help="检索一条查询并打印结果，用于验证")
    parser.add_argument("--k", type=int, default=5, help="配合 --search 使用，返回条数")
    parser.add_argument("--config", default=None, help="config.json 路径")
    parser.add_argument("--verbose", action="store_true", help="打印调试日志")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )

    config = AppConfig.from_file(args.config)
    rag = RAGSystem(config)

    if args.stats or args.search:
        print(json.dumps(rag.stats(), ensure_ascii=False, indent=2))
        if args.search:
            print(f"\n检索：{args.search}\n" + "-" * 60)
            for index, record in enumerate(rag.search(args.search, args.k), start=1):
                print(
                    f"[{index}] score={record['score']} title={record['title']} "
                    f"source={record['source']}\n    {record['snippet'][:120]}..."
                )
        return 0

    paths = args.path or [str(config.corpus_dir)]
    if not args.path and not config.corpus_dir.exists():
        print(f"语料目录不存在：{config.corpus_dir}", file=sys.stderr)
        return 2

    result = rag.ingest_paths(paths, rebuild=args.rebuild)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("\n灌库后状态：")
    print(json.dumps(rag.stats(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
