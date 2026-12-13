"""HTTP 接口端到端自检（需要后端已启动）。

用法：
    # 终端 A
    .venv\\Scripts\\python.exe main.py
    # 终端 B
    .venv\\Scripts\\python.exe scripts\\smoke_api.py --base-url http://127.0.0.1:8080

覆盖：/health、/health/deep、/api/v1/meta/options、/api/v1/knowledge/stats、
      /api/v1/knowledge/search、POST /api/v1/chat/stream（SSE 事件顺序校验）、
      GET /api/v1/chat/history、POST /api/v1/chat/reset、POST /api/v1/chat/run
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import httpx

ROOT = Path(__file__).resolve().parents[1]
CHECKS: List[tuple[str, bool, str]] = []


def check(name: str, passed: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(passed), detail))
    print(f"  [{'PASS' if passed else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")


def stream_chat(client: httpx.Client, base_url: str, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """按 SSE 协议读取事件流。"""
    events: List[Dict[str, Any]] = []
    with client.stream("POST", f"{base_url}/api/v1/chat/stream", json=payload, timeout=300.0) as response:
        check("SSE 状态码 200", response.status_code == 200, f"HTTP {response.status_code}")
        check(
            "SSE Content-Type 正确",
            "text/event-stream" in response.headers.get("content-type", ""),
            response.headers.get("content-type", ""),
        )
        buffer = ""
        for chunk in response.iter_text():
            buffer += chunk
            while "\n\n" in buffer:
                raw, buffer = buffer.split("\n\n", 1)
                for line in raw.splitlines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        events.append(json.loads(line[5:].strip()))
                    except json.JSONDecodeError:
                        pass
    return events


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="art-mentor HTTP 接口自检")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--query", default="我是河南美术生，统考 235 分、文化课 480 分，想学视觉传达设计，怎么填志愿？")
    parser.add_argument("--thread-id", default="api_smoke")
    parser.add_argument("--user-id", default="api_smoke_user")
    args = parser.parse_args(argv)
    base = args.base_url.rstrip("/")

    with httpx.Client(timeout=60.0) as client:
        print("\n[1] 基础接口")
        health = client.get(f"{base}/health")
        check("GET /health", health.status_code == 200, health.text[:120])
        check("健康检查返回 service 名", health.json().get("service") == "art-mentor-backend")

        deep = client.get(f"{base}/health/deep")
        check("GET /health/deep", deep.status_code == 200)
        if deep.status_code == 200:
            print(json.dumps(deep.json(), ensure_ascii=False, indent=2)[:1500])

        options = client.get(f"{base}/api/v1/meta/options")
        check("GET /api/v1/meta/options", options.status_code == 200)
        if options.status_code == 200:
            payload = options.json()
            check("选项含省份与科类", bool(payload.get("provinces")) and bool(payload.get("exam_categories")))

        print("\n[2] 知识库")
        stats = client.get(f"{base}/api/v1/knowledge/stats")
        check("GET /api/v1/knowledge/stats", stats.status_code == 200, stats.text[:160])
        if stats.status_code == 200:
            print(json.dumps(stats.json(), ensure_ascii=False))
            check("知识库已有分块", int(stats.json().get("chunks") or 0) > 0, f"chunks={stats.json().get('chunks')}")

        search = client.get(f"{base}/api/v1/knowledge/search", params={"q": "综合分折算", "k": 3})
        check("GET /api/v1/knowledge/search", search.status_code == 200)
        if search.status_code == 200:
            results = search.json().get("results") or []
            check("检索有结果", bool(results), f"{len(results)} 条")
            if results:
                print(f"    首条：{results[0].get('title')} score={results[0].get('score')}")

        print("\n[3] 流式对话（SSE）")
        payload = {
            "query": args.query,
            "user_id": args.user_id,
            "thread_id": args.thread_id,
            "tenant_id": "default_tenant",
            "profile": {"province": "河南", "category": "美术与设计类", "culture_score": 480, "province_score": 235},
            "max_iterations": 1,
        }
        events = stream_chat(client, base, payload)
        kinds = [event.get("type") for event in events]
        print(f"    事件序列：{kinds}")
        check("收到 status 事件", "status" in kinds)
        check("收到 phase 事件", "phase" in kinds)
        check("收到 route 事件", "route" in kinds)
        check("收到 final 事件", "final" in kinds)
        check("收到 done 事件", kinds[-1] == "done" if kinds else False, f"末条={kinds[-1] if kinds else 'N/A'}")
        final = next((event for event in events if event.get("type") == "final"), {})
        check("final 含正文", len(str(final.get("answer") or "")) > 50, f"{len(str(final.get('answer') or ''))} 字")
        check("final 含来源", bool(final.get("sources")), f"{len(final.get('sources') or [])} 条")
        recommendations = final.get("recommendations") or {}
        check("final 含冲稳保建议", sum(len(v or []) for v in recommendations.values()) > 0)
        print(f"    answer 预览：{str(final.get('answer') or '')[:180]}...")

        print("\n[4] 历史 / 重置 / 非流式")
        history = client.get(
            f"{base}/api/v1/chat/history",
            params={"thread_id": args.thread_id, "user_id": args.user_id, "limit": 20},
        )
        check("GET /api/v1/chat/history", history.status_code == 200, history.text[:160])
        if history.status_code == 200:
            messages = history.json().get("messages") or []
            check("历史已落库", len(messages) >= 2, f"{len(messages)} 条")

        run = client.post(
            f"{base}/api/v1/chat/run",
            json={
                "query": "你好，随便聊聊",
                "user_id": args.user_id,
                "thread_id": f"{args.thread_id}_chat",
                "max_iterations": 1,
            },
            timeout=300.0,
        )
        check("POST /api/v1/chat/run", run.status_code == 200, run.text[:160])
        if run.status_code == 200:
            check("闲聊路由为 chitchat", run.json().get("route") == "chitchat", str(run.json().get("route")))
            check("闲聊有回复", len(str(run.json().get("answer") or "")) > 0)

        reset = client.post(
            f"{base}/api/v1/chat/reset",
            json={"thread_id": args.thread_id, "user_id": args.user_id, "tenant_id": "default_tenant"},
        )
        check("POST /api/v1/chat/reset", reset.status_code == 200, reset.text[:160])

    print("\n" + "=" * 78)
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = [name for name, ok, _ in CHECKS if not ok]
    print(f"接口自检结果：{passed}/{len(CHECKS)} 通过")
    if failed:
        print("未通过项：" + "；".join(failed))
    print("=" * 78)
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
