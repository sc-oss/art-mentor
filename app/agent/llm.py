"""模型工厂。

支持三种 provider（通过 .env 的 LLM_PROVIDER 或 config.json 的 llm_provider 切换）：
  * tongyi：阿里云百炼 / DashScope 的 ChatTongyi（默认）
  * openai：任意 OpenAI 兼容服务（需要安装 langchain-openai 并配置 LLM_BASE_URL）
  * mock  ：离线假模型，按提示词里的【任务:xxx】返回确定性的示例输出，
            用于没有 API Key 时跑通全链路 / 单元自测 / 前端联调

对外暴露：`build_chat_model()`、`invoke_text()` 与 `stream_text()`。
节点只依赖 `invoke_text(llm, system_prompt, user_prompt) -> str`（或流式的 `stream_text`），便于替换与测试。
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Sequence

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from .config import AppConfig
from .prompts import PROMPTS

logger = logging.getLogger("art_mentor.llm")

TASK_TAG_RE = re.compile(r"【任务:([a-zA-Z_]+)】")


class LLMError(RuntimeError):
    """模型调用失败（配置缺失、网络错误、鉴权失败等）。"""


# --------------------------------------------------------------------------- #
# 离线 Mock 模型
# --------------------------------------------------------------------------- #
_MOCK_PROFILE_JSON: Dict[str, Any] = {
    "profile": {
        "province": "河南",
        "category": "美术与设计类",
        "culture_score": 480,
        "province_score": 235,
        "province_rank": 8600,
        "preferred_majors": ["视觉传达设计", "数字媒体艺术"],
        "preferred_cities": ["杭州", "成都"],
        "priority": "录取概率优先",
    },
    "missing": ["grade"],
    "questions": ["你是 2025 届还是 2026 届考生？"],
}

_MOCK_RESPONSES: Dict[str, Dict[str, Any]] = {
    "intent": {
        "related": True,
        "category": "院校推荐",
        "confidence": 0.92,
        "reason": "用户在询问院校与专业推荐，属于志愿填报范畴。",
    },
    "profile": _MOCK_PROFILE_JSON,
    "plan": {
        "analysis": "先查当年投档规则与综合分口径，再查目标院校近年录取位次。",
        "queries": [
            {"channel": "local", "query": "艺术类平行志愿 投档规则 综合分折算", "reason": "确认口径"},
            {"channel": "local", "query": "冲稳保梯度 设置方法", "reason": "确定梯度比例"},
            {"channel": "web", "query": "河南 美术与设计类 2024 综合分 一分一段", "reason": "定位位次"},
        ],
    },
    "evidence": {
        "evidence": [
            {
                "source_id": "WEB1_1-1",
                "key_points": ["示例：某院校 2024 年美术类综合分投档线", "按综合分排序投档"],
                "reliability": "中",
                "relevance": 0.82,
                "summary": "可用于估算目标院校的分数区间。",
            }
        ]
    },
    "fuse": {
        "fusion": "两路证据在综合分口径上一致，但缺少当年招生计划数据，建议补充检索。",
        "evidence_pool": [
            {
                "source_id": "LOC1_1-1",
                "claim": "平行志愿按综合分从高到低投档，投档比例通常为 1:1。",
                "support_level": "强",
                "note": "各省细则略有差异。",
            }
        ],
        "audit_flags": [
            {"type": "时效风险", "detail": "示例分数为历史数据，需以当年公布为准。"}
        ],
        "gaps": ["该校当年在生源省的艺术类招生计划数"],
    },
    "recommend": {
        "summary": "按 3:4:3 设置冲稳保梯度，优先保证不滑档；分数与位次为演示数据，请以官方公布为准。",
        "chong": [
            {
                "college": "四川美术学院",
                "major": "视觉传达设计",
                "stage": "本科提前批",
                "refer_score": "综合分 71.2 / 位次约 8200（示例）",
                "probability": "30%-45%",
                "reason": "依据 [LOC1_1-1] 的平行志愿投档规则与示例位次区间。",
                "risk": "招生计划少且波动大，需关注单科成绩要求。",
            }
        ],
        "wen": [
            {
                "college": "湖北美术学院",
                "major": "视觉传达设计",
                "stage": "本科提前批",
                "refer_score": "综合分 68.5 / 位次约 11000（示例）",
                "probability": "55%-70%",
                "reason": "与考生位次匹配度较高，梯度合理。",
                "risk": "热门专业可能被调剂，注意是否服从调剂。",
            }
        ],
        "bao": [
            {
                "college": "广西艺术学院",
                "major": "数字媒体艺术",
                "stage": "本科批",
                "refer_score": "综合分 63.0 / 位次约 18000（示例）",
                "probability": "88% 以上",
                "reason": "保底梯度充足，可有效避免滑档。",
                "risk": "地域与就业资源需结合个人偏好权衡。",
            }
        ],
        "gaps": ["2025 年分省招生计划"],
        "follow_up_questions": ["你能接受的专业调剂范围是什么？", "是否参加过校考并取得合格证？"],
    },
    "reflect": {
        "queries": [
            {"channel": "web", "query": "四川美术学院 2025 招生计划 河南 美术类", "reason": "补齐招生计划缺口"}
        ]
    },
}

_MOCK_CHITCHAT_REPLY = (
    "你好，我是鲸导师，专门陪艺术生把志愿这件事想清楚。\n\n"
    "现在想聊点别的也完全没问题。等你需要的时候，把省份、科类、文化课与统考成绩告诉我，"
    "我就能帮你排一版冲稳保的院校专业梯度。"
)

_MOCK_CONSULT_ANSWER = """### 综合分折算

湖南美术与设计类：综合成绩 = 文化成绩×30% + 专业统考成绩×70%。文化课占 30%，专业统考占 70%；专业统考成绩使用原始分（满分 300），不做 750 折算，结果保留 1 位小数。

> 折算口径以生源省当年艺术类招生工作实施办法与官方公布为准。
"""

_MOCK_FOLLOWUP_ANSWER = """### 追问答复

上一轮推荐卡片的院校专业组可以作为参考。关于你问的学费、公办民办或具体录取机会等信息，目前没有检索到足够权威的数据，建议查看各校当年招生章程与招生计划；不要仅凭往年信息判断。

> 学费、招生计划与录取要求以院校当年公布的招生章程为准。
"""


_MOCK_FINAL_ANSWER = """### 成绩分析

- 综合分：**71.2 分**（文化课(百分制)×0.5 + 专业(百分制)×0.5）
- 文化 / 统考：480 / 235

### 志愿建议

共 20 条：冲 5 / 稳 10 / 保 5，已按三档展示在下方。

> 分数、位次与投档线仅供参考，请以省级招生考试机构及院校招生章程公布的信息为准；本建议不构成录取承诺。
"""


class MockChatModel:
    """离线假模型：接口与 LangChain ChatModel 的 `invoke` 保持一致。"""

    def __init__(self, model: str = "mock", temperature: float = 0.0, **_ignored: Any) -> None:
        self.model = model
        self.temperature = temperature

    # -- 内部 --
    @staticmethod
    def _task_of(messages: Sequence[BaseMessage]) -> str:
        for message in messages:
            content = message.content if isinstance(message.content, str) else str(message.content)
            found = TASK_TAG_RE.search(content)
            if found:
                return found.group(1)
        return ""

    @staticmethod
    def _mock_route(prompt: str) -> str:
        query = ""
        has_prev = False
        for line in prompt.splitlines():
            if line.startswith("用户输入："):
                query = line.split("：", 1)[1]
            elif line.startswith("上一轮是否有推荐卡片："):
                has_prev = line.strip().endswith("true")
        neg = any(
            keyword in query
            for keyword in ("不要推荐", "不用推荐", "只想知道", "只想了解", "只要规则", "别给", "只讲")
        )
        if neg:
            mode, confidence = "consult", 0.95
        elif any(keyword in query for keyword in ("重排", "再推荐", "换一版", "补充几所", "加几所")):
            mode, confidence = "recommend", 0.9
        elif has_prev and any(
            keyword in query for keyword in ("这些院校", "这些学校", "上面", "其中", "学费", "公办", "民办")
        ):
            mode, confidence = "followup", 0.85
        elif any(keyword in query for keyword in ("推荐", "冲稳保", "哪些学校", "能上哪", "志愿方案")):
            mode, confidence = "recommend", 0.9
        elif any(
            keyword in query
            for keyword in ("怎么折算", "怎么算", "各占多少", "是什么", "条件", "规则", "政策", "区别", "就业")
        ):
            mode, confidence = "consult", 0.9
        elif any(
            keyword in query
            for keyword in ("好难", "好累", "压力", "焦虑", "难过", "心情", "烦", "崩溃", "想哭", "开心", "迷茫", "摆烂")
        ):
            mode, confidence = "chitchat", 0.85
        else:
            mode, confidence = "clarify", 0.3
        return json.dumps(
            {
                "response_mode": mode,
                "confidence": confidence,
                "reason": "离线 Mock 路由",
                "explicit_recommend": mode == "recommend",
                "knowledge_question": mode == "consult",
                "negates_recommend": neg,
                "references_previous": has_prev,
            },
            ensure_ascii=False,
        )

    def _render(self, messages: Sequence[BaseMessage]) -> str:
        task = self._task_of(messages)
        if task == "chitchat":
            return _MOCK_CHITCHAT_REPLY
        if task == "finalize":
            return _MOCK_FINAL_ANSWER
        if task == "finalize_consult":
            return _MOCK_CONSULT_ANSWER
        if task == "finalize_followup":
            return _MOCK_FOLLOWUP_ANSWER
        if task == "route":
            prompt = "\n".join(
                message.content if isinstance(message.content, str) else str(message.content)
                for message in messages
            )
            return self._mock_route(prompt)
        if task == "intent":
            # 让 Mock 尊重规则引擎的初判，否则「你好呀」这类输入会被误判为志愿填报
            prompt = "\n".join(
                message.content if isinstance(message.content, str) else str(message.content)
                for message in messages
            )
            if "规则引擎初判：不相关" in prompt:
                return json.dumps(
                    {
                        "related": False,
                        "category": "闲聊",
                        "confidence": 0.85,
                        "reason": "属于问候或闲聊，与志愿填报无关。",
                    },
                    ensure_ascii=False,
                )
            return json.dumps(_MOCK_RESPONSES["intent"], ensure_ascii=False)
        payload = _MOCK_RESPONSES.get(task)
        if payload is None:
            return "（离线 Mock 模型未定义该任务的示例输出）"
        return json.dumps(payload, ensure_ascii=False)

    # -- 对外 --
    def invoke(self, messages: Sequence[BaseMessage], **_kwargs: Any) -> AIMessage:
        return AIMessage(content=self._render(messages))

    async def ainvoke(self, messages: Sequence[BaseMessage], **kwargs: Any) -> AIMessage:
        return self.invoke(messages, **kwargs)

    def stream(self, messages: Sequence[BaseMessage], **_kwargs: Any):
        """模拟流式输出：把确定性文本切成若干块，便于联调 answer_delta。"""
        text = self._render(messages)
        if not text:
            return
        step = max(12, len(text) // 12)
        for start in range(0, len(text), step):
            yield AIMessage(content=text[start : start + step])


# --------------------------------------------------------------------------- #
# 真实模型
# --------------------------------------------------------------------------- #
#: 辅助任务 → 默认走 fast_model（qwen-flash 等小模型）；质量敏感任务仍用主模型
FAST_TASKS = frozenset({"intent", "route", "profile", "plan", "evidence", "reflect"})


def model_for_task(config: AppConfig, task: str) -> str:
    """按任务选择模型：辅助任务优先 fast_model，未配置则回退 model。"""
    fast = str(getattr(config, "fast_model", "") or "").strip()
    if fast and task in FAST_TASKS:
        return fast
    return str(config.model or "")


def _build_tongyi(config: AppConfig, temperature: float, *, model_name: Optional[str] = None) -> Any:
    """构造 ChatTongyi。

    注意（踩过的坑）：langchain-community 0.4.x 的 ChatTongyi 字段名是 `model_name`
    （`model` 只是 alias），并且**没有** `temperature` 一等字段。
    若按字段名盲目过滤 kwargs，`model` 会被丢掉、模型回落到 `qwen-turbo`，
    在只开通了部分模型的账号上会得到一个被上游掩盖成 `KeyError('request')` 的错误响应。
    因此这里显式映射字段名，并把采样参数通过 `model_kwargs` 透传。
    """
    try:
        from langchain_community.chat_models import ChatTongyi
    except ImportError as exc:  # pragma: no cover
        raise LLMError("未安装 langchain-community，无法使用 tongyi provider") from exc

    if not config.api_key:
        raise LLMError("缺少 DASHSCOPE_API_KEY（请在 .env 中配置，或设置 LLM_PROVIDER=mock）")

    fields = set(getattr(ChatTongyi, "model_fields", {}) or {})
    selected = (model_name or config.model or "").strip() or "qwen-plus"
    kwargs: Dict[str, Any] = {"dashscope_api_key": config.api_key}
    if "model_name" in fields:
        kwargs["model_name"] = selected
    elif "model" in fields:  # pragma: no cover - 兼容旧版本
        kwargs["model"] = selected
    if "max_retries" in fields:
        kwargs["max_retries"] = max(0, config.llm_max_retries)

    # 采样参数走 model_kwargs（会被合并进 DashScope 请求参数）
    model_kwargs: Dict[str, Any] = {"temperature": max(0.0, min(float(temperature), 2.0))}
    if "model_kwargs" in fields:
        kwargs["model_kwargs"] = model_kwargs
    logger.debug("ChatTongyi 初始化：model=%s temperature=%s", selected, temperature)
    return ChatTongyi(**kwargs)


def _build_openai(config: AppConfig, temperature: float, *, model_name: Optional[str] = None) -> Any:
    try:
        from langchain_openai import ChatOpenAI
    except ImportError as exc:
        raise LLMError(
            "未安装 langchain-openai，无法使用 openai provider（可 pip install langchain-openai）"
        ) from exc
    if not config.api_key:
        raise LLMError("缺少 api_key（OpenAI 兼容服务的密钥）")
    selected = (model_name or config.model or "").strip()
    kwargs: Dict[str, Any] = {
        "model": selected,
        "temperature": temperature,
        "api_key": config.api_key,
        "timeout": config.llm_timeout,
        "max_retries": max(0, config.llm_max_retries),
    }
    if config.llm_base_url:
        kwargs["base_url"] = config.llm_base_url
    return ChatOpenAI(**kwargs)


def build_chat_model(config: AppConfig, *, task: str = "default", temperature: float = 0.2) -> Any:
    """按配置构造聊天模型实例。

    辅助任务（intent/profile/plan/evidence/reflect）可用 fast_model 小模型加速；
    recommend/finalize 等质量敏感任务仍使用主模型。
    """
    provider = (config.llm_provider or "tongyi").lower()
    started = time.perf_counter()
    model_name = model_for_task(config, task)
    if provider == "mock":
        model = MockChatModel(model="mock", temperature=temperature)
    elif provider == "tongyi":
        model = _build_tongyi(config, temperature, model_name=model_name)
    elif provider == "openai":
        model = _build_openai(config, temperature, model_name=model_name)
    else:
        raise LLMError(f"不支持的 LLM_PROVIDER: {provider}")
    logger.debug(
        "模型构建完成 task=%s provider=%s model=%s 耗时=%.2fs",
        task, provider, model_name, time.perf_counter() - started,
    )
    return model


def _content_text(content: Any) -> str:
    """把 LangChain 的 content（字符串或 content blocks）统一成纯文本。"""
    if isinstance(content, list):
        return "".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in content
        )
    return str(content or "")


def stream_text(
    model: Any,
    system_prompt: str,
    user_prompt: str,
):
    """流式调用模型，逐段 yield 纯文本；模型没有 stream 方法时退化为 invoke_text。"""
    messages: List[BaseMessage] = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=user_prompt),
    ]
    stream = getattr(model, "stream", None)
    if not callable(stream):
        yield invoke_text(model, system_prompt, user_prompt)
        return
    for chunk in stream(messages):
        text = _content_text(getattr(chunk, "content", chunk))
        if text:
            yield text


def invoke_text(
    model: Any,
    system_prompt: str,
    user_prompt: str,
    *,
    retries: int = 1,
    retry_delay: float = 1.0,
) -> str:
    """统一调用入口：返回纯文本内容，失败时按 retries 重试。"""
    messages: List[BaseMessage] = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=user_prompt),
    ]
    last_error: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            result = model.invoke(messages)
            content = _content_text(getattr(result, "content", result))
            return content.strip()
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            logger.warning("模型调用失败（第 %s 次）：%s", attempt + 1, exc)
            if attempt < retries:
                time.sleep(retry_delay * (attempt + 1))
    # DashScope 的错误响应有时会被上游包装成 KeyError('request')，这里补一句可操作的提示
    hint = ""
    if isinstance(last_error, KeyError) or "request" in str(last_error):
        hint = (
            "（服务端返回了错误响应但被上游掩盖：通常是模型名不可用、无权限或额度不足，"
            "请核对 .env 中的 MODEL 是否已在该账号开通）"
        )
    raise LLMError(f"模型调用失败：{last_error}{hint}") from last_error


def task_prompt(task: str) -> str:
    """取某个任务的 system prompt。"""
    try:
        return PROMPTS[task]
    except KeyError as exc:  # pragma: no cover
        raise KeyError(f"未定义的提示词任务: {task}") from exc


__all__ = [
    "LLMError",
    "MockChatModel",
    "build_chat_model",
    "invoke_text",
    "stream_text",
    "task_prompt",
]
