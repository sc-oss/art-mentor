"""外部依赖连通性自检脚本。

只做只读探测，不写入任何业务数据：
  * TCP 连通性：Milvus / PostgreSQL / Redis
  * HTTP 可用性与鉴权：DashScope 对话、DashScope 向量化、博查联网搜索

用法：
    python scripts/check_services.py            # 全量探测
    python scripts/check_services.py --only http
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

load_dotenv(ROOT / ".env") if load_dotenv else None

import httpx  # noqa: E402

DASHSCOPE_CHAT = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
DASHSCOPE_EMBED_COMPAT = "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings"
DASHSCOPE_EMBED_NATIVE = (
    "https://dashscope.aliyuncs.com/api/v1/services/embeddings/text-embedding/text-embedding"
)
BOCHA_SEARCH = "https://api.bocha.cn/v1/web-search"

OK = "[ OK ]"
FAIL = "[FAIL]"


def mask(host: str) -> str:
    """对主机地址做脱敏，避免日志里出现内网地址。"""
    if not host:
        return "<empty>"
    parts = host.split(".")
    if len(parts) == 4:
        return f"{parts[0]}.{parts[1]}.*.{parts[3]}"
    return host[:3] + "***" if len(host) > 3 else "***"


def tcp_check(name: str, host: str, port: int, timeout: float = 5.0) -> bool:
    if not host or not port:
        print(f"{FAIL} {name:<10} 未配置")
        return False
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            print(f"{OK} {name:<10} {mask(host)}:{port} 可连通")
            return True
    except Exception as exc:  # noqa: BLE001
        print(f"{FAIL} {name:<10} {mask(host)}:{port} -> {type(exc).__name__}: {exc}")
        return False


def _split_host_port(value: str, default_port: int) -> tuple[str, int]:
    value = (value or "").strip()
    if not value:
        return "", 0
    if "://" in value:
        parsed = urlparse(value)
        return parsed.hostname or "", parsed.port or default_port
    if ":" in value:
        host, _, port = value.rpartition(":")
        if port.isdigit():
            return host, int(port)
    return value, default_port


def check_tcp() -> None:
    print("\n== TCP 连通性 ==")
    milvus_host, milvus_port = _split_host_port(os.getenv("MILVUS_HOST", ""), 19530)
    pg_host, pg_port = _split_host_port(os.getenv("POSTGRES_DSN", ""), 5432)
    redis_host, redis_port = _split_host_port(os.getenv("REDIS_URL", ""), 6379)
    tcp_check("Milvus", milvus_host, int(os.getenv("MILVUS_PORT") or milvus_port or 19530))
    tcp_check("Postgres", pg_host, pg_port)
    tcp_check("Redis", redis_host, redis_port)


def check_http() -> None:
    print("\n== HTTP 服务 ==")
    key = os.getenv("DASHSCOPE_API_KEY", "")
    model = os.getenv("MODEL", "qwen-plus")
    embed_model = os.getenv("EMBEDDING_MODEL", "text-embedding-v1")
    bocha_key = os.getenv("BOCHA_API_KEY", "")

    with httpx.Client(timeout=30.0) as client:
        # 1) DashScope 对话
        if not key:
            print(f"{FAIL} DashScope chat    未配置 DASHSCOPE_API_KEY")
        else:
            try:
                resp = client.post(
                    DASHSCOPE_CHAT,
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": "只回复两个字：可用"}],
                        "max_tokens": 16,
                        "temperature": 0.0,
                    },
                )
                if resp.status_code == 200:
                    content = (
                        resp.json().get("choices", [{}])[0].get("message", {}).get("content", "")
                    )
                    print(f"{OK} DashScope chat    model={model} 回复={content!r}")
                else:
                    print(f"{FAIL} DashScope chat    HTTP {resp.status_code}: {resp.text[:200]}")
            except Exception as exc:  # noqa: BLE001
                print(f"{FAIL} DashScope chat    {type(exc).__name__}: {exc}")

        # 2) DashScope 向量化
        if not key:
            print(f"{FAIL} DashScope embed   未配置 DASHSCOPE_API_KEY")
        else:
            dim = None
            try:
                resp = client.post(
                    DASHSCOPE_EMBED_COMPAT,
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json={"model": embed_model, "input": "艺术类本科提前批投档规则"},
                )
                if resp.status_code == 200:
                    dim = len(resp.json()["data"][0]["embedding"])
                    print(f"{OK} DashScope embed   compatible-mode model={embed_model} dim={dim}")
                else:
                    print(
                        f"{FAIL} DashScope embed   compatible-mode HTTP {resp.status_code}: "
                        f"{resp.text[:160]}"
                    )
            except Exception as exc:  # noqa: BLE001
                print(f"{FAIL} DashScope embed   compatible-mode {type(exc).__name__}: {exc}")

            if dim is None:
                try:
                    resp = client.post(
                        DASHSCOPE_EMBED_NATIVE,
                        headers={
                            "Authorization": f"Bearer {key}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "model": embed_model,
                            "input": {"texts": ["艺术类本科提前批投档规则"]},
                            "parameters": {"text_type": "query"},
                        },
                    )
                    if resp.status_code == 200:
                        dim = len(resp.json()["output"]["embeddings"][0]["embedding"])
                        print(f"{OK} DashScope embed   native-api model={embed_model} dim={dim}")
                    else:
                        print(
                            f"{FAIL} DashScope embed   native-api HTTP {resp.status_code}: "
                            f"{resp.text[:160]}"
                        )
                except Exception as exc:  # noqa: BLE001
                    print(f"{FAIL} DashScope embed   native-api {type(exc).__name__}: {exc}")

        # 3) 博查联网搜索
        if not bocha_key:
            print(f"{FAIL} Bocha search      未配置 BOCHA_API_KEY")
        else:
            try:
                resp = client.post(
                    BOCHA_SEARCH,
                    headers={
                        "Authorization": f"Bearer {bocha_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "query": "中央美术学院 2024 录取分数线",
                        "summary": True,
                        "freshness": "noLimit",
                        "count": 2,
                    },
                )
                if resp.status_code == 200:
                    payload = resp.json()
                    pages = (payload.get("data") or {}).get("webPages") or {}
                    values = pages.get("value") or pages.get("items") or []
                    titles = [item.get("name", "") for item in values][:2]
                    print(f"{OK} Bocha search      hits={len(values)} titles={titles}")
                else:
                    print(f"{FAIL} Bocha search      HTTP {resp.status_code}: {resp.text[:200]}")
            except Exception as exc:  # noqa: BLE001
                print(f"{FAIL} Bocha search      {type(exc).__name__}: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="art-mentor 外部依赖连通性自检")
    parser.add_argument("--only", choices=["tcp", "http"], default=None)
    args = parser.parse_args()

    print(f"项目根目录: {ROOT}")
    print(f".env 存在: {(ROOT / '.env').exists()}")
    if args.only in (None, "tcp"):
        check_tcp()
    if args.only in (None, "http"):
        check_http()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
