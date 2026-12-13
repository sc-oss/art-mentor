"""art-mentor 启动入口。

用法：
    .venv\\Scripts\\python.exe main.py                     # 0.0.0.0:8000
    .venv\\Scripts\\python.exe main.py --port 9000 --reload
    .venv\\Scripts\\python.exe main.py --host 127.0.0.1

等价命令：
    .venv\\Scripts\\python.exe -m uvicorn app.app_main:app --port 8000
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    from app.backend.config import AppSettings

    defaults = AppSettings()
    parser = argparse.ArgumentParser(description="启动 art-mentor 后端服务")
    parser.add_argument("--host", default=defaults.host, help=f"监听地址（默认 {defaults.host}）")
    parser.add_argument("--port", type=int, default=defaults.port, help=f"监听端口（默认 {defaults.port}）")
    parser.add_argument("--reload", action="store_true", default=defaults.reload, help="开启热重载（开发用）")
    parser.add_argument(
        "--log-level",
        default=defaults.log_level.lower(),
        choices=["critical", "error", "warning", "info", "debug", "trace"],
        help="uvicorn 日志级别",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    # 先确保 .env 被加载（AppConfig 读取的是进程环境变量）
    from dotenv import load_dotenv

    load_dotenv(ROOT_DIR / ".env")

    args = parse_args(argv)
    import uvicorn

    uvicorn.run(
        "app.app_main:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level=args.log_level,
        app_dir=str(ROOT_DIR),
    )


if __name__ == "__main__":
    main()
