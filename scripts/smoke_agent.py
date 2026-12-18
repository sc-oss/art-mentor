"""Agent 链路端到端自检（不启动 HTTP 服务）。

用法：
    # 用真实模型（需要 .env 里的 DASHSCOPE_API_KEY）
    .venv\\Scripts\\python.exe scripts\\smoke_agent.py --ingest

    # 完全离线：使用 Mock 模型跑通链路（不需要任何 Key）
    .venv\\Scripts\\python.exe scripts\\smoke_agent.py --mock --ingest

自检项：
    1. 运行时初始化（RAG / 记忆 / checkpointer / 图编译）
    2. 相关输入走志愿填报链路，且并行扇出的 fuse 节点只执行一次
    3. 不相关输入走 chitchat 分支
    4. 三档志愿建议、来源引用、最终正文是否产出
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from app.agent.config import AppConfig  # noqa: E402
from app.agent.runtime import AgentRuntime  # noqa: E402

VOLUNTEER_QUERY = "我是河南美术生，统考 235 分，文化课 480 分，想学视觉传达设计，帮我推荐几所院校"
CHITCHAT_QUERY = "你好呀，今天心情不错"

CHECKS: list[tuple[str, bool, str]] = []
STARTED_AT = time.perf_counter()


def check(name: str, passed: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(passed), detail))
    print(f"  [{'PASS' if passed else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")


def run_once(
    runtime: AgentRuntime,
    query: str,
    *,
    thread_id: str,
    label: str,
    reset: bool = True,
    tenant_id: str = "smoke_tenant",
    user_id: str = "smoke_user",
    max_iterations: int = 1,
) -> tuple[dict, list[dict]]:
    if reset:
        runtime.reset_thread(thread_id=thread_id, user_id=user_id, tenant_id=tenant_id)
    events: list[dict] = []

    def emit(event: dict) -> None:
        events.append(event)
        kind = event.get("type")
        if kind == "phase":
            print(f"    · phase[{event.get('node')}] {event.get('message')}")
        elif kind == "route":
            print(f"    · route={event.get('route')} ({event.get('reason')})")
        elif kind == "sources":
            print(f"    · sources[{event.get('channel')}] {len(event.get('sources') or [])} 条")
        elif kind == "recommendation":
            recs = event.get("recommendations") or {}
            counts = {key: len(value or []) for key, value in recs.items()}
            print(f"    · recommendation 冲稳保={counts}")
        elif kind == "profile":
            print(f"    · profile 缺失字段={event.get('missing')}")

    print(f"\n=== {label}：{query}")
    started = time.perf_counter()
    result = runtime.stream(
        query=query,
        user_id=user_id,
        thread_id=thread_id,
        tenant_id=tenant_id,
        emit=emit,
        max_iterations=max_iterations,
        profile={"province": "河南", "category": "美术与设计类", "culture_score": 480, "province_score": 235},
    )
    print(f"    耗时 {time.perf_counter() - started:.1f}s")
    return result, events


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="art-mentor Agent 链路自检")
    parser.add_argument("--mock", action="store_true", help="强制使用离线 Mock 模型")
    parser.add_argument("--ingest", action="store_true", help="自检前先把 data/corpus 灌入知识库")
    parser.add_argument("--rebuild", action="store_true", help="灌库前清空")
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=1,
        help="自检使用的补搜轮次上限（默认 1，控制耗时与费用）",
    )
    parser.add_argument("--config", default=None, help="config.json 路径")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    import logging

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )

    config = AppConfig.from_file(args.config)
    if args.mock:
        config = config.with_overrides(llm_provider="mock")

    print("=" * 78)
    print("art-mentor Agent 自检")
    print("=" * 78)
    print(f"模型 provider={config.llm_provider} model={config.model}")
    print(f"RAG collection={config.rag_collection} corpus={config.corpus_dir}")

    runtime = AgentRuntime(config)
    try:
        runtime.ensure_ready()
        print("\n[1] 运行时健康摘要")
        print(json.dumps(runtime.health(), ensure_ascii=False, indent=2))
        check("运行时初始化完成", runtime._ready)  # noqa: SLF001

        if args.ingest:
            print("\n[2] 灌入种子语料")
            result = runtime.ingest(rebuild=args.rebuild)
            print(json.dumps(result, ensure_ascii=False))
            check("语料灌入成功", int(result.get("chunks") or 0) > 0, f"chunks={result.get('chunks')}")

        print("\n[3] 知识库检索抽查")
        hits = runtime.knowledge_search("综合分折算 位次法", 3)
        print(json.dumps(hits, ensure_ascii=False, indent=2)[:800])
        check("知识库可检索到内容", bool(hits), f"命中 {len(hits)} 条")

        result, events = run_once(
            runtime,
            VOLUNTEER_QUERY,
            thread_id="smoke_volunteer",
            label="相关输入（志愿填报链路）",
            max_iterations=args.max_iterations,
        )
        phases = [event.get("node") for event in events if event.get("type") == "phase"]
        counter = Counter(phases)
        print(f"    节点执行序列：{phases}")
        check("意图判定为志愿填报", result.get("route") == "volunteer", f"route={result.get('route')}")
        check("画像已抽取", bool(result.get("profile")), str(result.get("profile"))[:120])
        check("两路检索都执行", counter.get("web_search", 0) >= 1 and counter.get("local_rag", 0) >= 1)
        check(
            "并行扇出后每轮只触发一次 fuse",
            counter.get("fuse", 0) == counter.get("web_search", 0) == counter.get("local_rag", 0),
            f"web_search={counter.get('web_search', 0)} local_rag={counter.get('local_rag', 0)} fuse={counter.get('fuse', 0)}",
        )
        check(
            "补搜轮次受 max_iterations 约束",
            counter.get("reflect", 0) <= args.max_iterations,
            f"reflect={counter.get('reflect', 0)} max_iterations={args.max_iterations}",
        )
        check("产出最终正文", len(str(result.get("answer") or "")) > 80, f"{len(str(result.get('answer') or ''))} 字")
        recommendations = result.get("recommendations") or {}
        total_recs = sum(len(value or []) for value in recommendations.values())
        check("产出冲稳保建议", total_recs > 0, f"共 {total_recs} 条")
        check("产出引用来源", bool(result.get("sources")), f"{len(result.get('sources') or [])} 条")
        if args.mock:
            answer_text = str(result.get("answer") or "")
            check(
                "正文含成绩分析且不含引用/参考资料",
                "### 成绩分析" in answer_text
                and "## 参考资料" not in answer_text
                and "[LOC" not in answer_text
                and "[WEB" not in answer_text,
            )

        chitchat_result, chitchat_events = run_once(
            runtime,
            CHITCHAT_QUERY,
            thread_id="smoke_chat",
            label="不相关输入（自由对话）",
            max_iterations=args.max_iterations,
        )
        chitchat_phases = [event.get("node") for event in chitchat_events if event.get("type") == "phase"]
        print(f"    节点执行序列：{chitchat_phases}")
        check("意图判定为闲聊", chitchat_result.get("route") == "chitchat", f"route={chitchat_result.get('route')}")
        check("闲聊未走检索链路", "web_search" not in chitchat_phases and "fuse" not in chitchat_phases)
        check("闲聊有回复", len(str(chitchat_result.get("answer") or "")) > 0)

        print("\n[4] 会话历史与记忆")
        history = runtime.history(thread_id="smoke_volunteer", user_id="smoke_user", tenant_id="smoke_tenant")
        print(f"    历史消息 {len(history.get('messages') or [])} 条")
        check("会话历史已持久化", len(history.get("messages") or []) >= 2)
        profile = runtime.get_profile(user_id="smoke_user", tenant_id="smoke_tenant")
        print(f"    长期记忆画像：{json.dumps(profile, ensure_ascii=False)[:200]}")
        check("考生画像已入长期记忆", bool(profile.get("province") or profile.get("category")))
        memory_stats = runtime.memory.get_memory_stats(user_id="smoke_user") if runtime.memory else {}
        print(f"    记忆统计：{json.dumps(memory_stats, ensure_ascii=False)[:300]}")
    finally:
        runtime.close()

    print("\n" + "=" * 78)
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    failed = [name for name, ok, _ in CHECKS if not ok]
    elapsed = time.perf_counter() - STARTED_AT
    mode = "mock(离线)" if args.mock else f"真实模型({config.model})"
    print(f"自检结果：{passed}/{len(CHECKS)} 通过 ｜ 模式={mode} ｜ 耗时={elapsed:.1f}s")
    if failed:
        print("未通过项：" + "；".join(failed))
    print("=" * 78)
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
