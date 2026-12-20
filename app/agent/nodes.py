"""LangGraph 节点实现。

链路设计（对应需求）：
    intent ──不相关──> chitchat ──> END
        └──相关──> profile -> plan ─┬─> web_search ─┐
                                    └─> local_rag  ─┴─> fuse -> recommend ─┬─> finalize -> END
                                                                           └─> reflect ─> web_search / local_rag

每个节点只写自己负责的字段；`messages` 用 add_messages reducer，其余字段为 last-write-wins。
节点内的 LLM 调用全部走 `invoke_text`，失败时回落到规则实现，保证链路不中断。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableConfig

from .config import AppConfig
from .llm import LLMError, build_chat_model, invoke_text, stream_text, task_prompt
from .rag import RAGSystem
from .route_log import append_route_decision
from .scores import (
    CATEGORY_MAJORS,
    get_primary_year,
    lookup_score_rank,
    major_display_for_category,
    majors_matching_category,
    query_admission_scores,
)
from .scoring import get_province_formula, supported_provinces
from .state import VolunteerState, merge_unique
from .text_clean import strip_citation_markers
from .tools import (
    default_search_plan,
    estimate_comprehensive_score,
    knowledge_base_search,
    web_search,
)

logger = logging.getLogger("art_mentor.nodes")

# 事件推送的线程本地兜底：SSE 消费者通常通过 config["configurable"]["emit"] 传入，
# 但在直接调用节点（如脚本自测）时用线程本地更方便。
_EMIT_LOCAL = threading.local()

# --------------------------------------------------------------------------- #
# 节点中文名（SSE 事件与前端时间线共用）
# --------------------------------------------------------------------------- #
NODE_LABELS: Dict[str, str] = {
    "intent": "意图识别",
    "chitchat": "自由对话",
    "profile": "考生画像",
    "plan": "检索规划",
    "web_search": "联网检索",
    "local_rag": "知识库检索",
    "fuse": "证据融合",
    "recommend": "志愿推荐",
    "finalize": "撰写建议",
    "reflect": "补充检索",
    "clarify": "需求确认",
}

NODE_ORDER = ["intent", "profile", "plan", "web_search", "local_rag", "fuse", "recommend", "finalize"]

# --------------------------------------------------------------------------- #
# 规则兜底：关键词判定
# --------------------------------------------------------------------------- #
RELATED_KEYWORDS = [
    "志愿", "填报", "院校", "学校", "专业", "录取", "投档", "批次", "提前批", "本科批",
    "分数线", "投档线", "位次", "排名", "一分一段", "线差", "综合分", "折算", "统考", "联考",
    "校考", "合格证", "艺考", "艺术类", "美术", "音乐", "舞蹈", "表演", "播音", "编导",
    "书法", "美院", "设计", "绘画", "雕塑", "动画", "调剂", "征集志愿", "滑档", "退档",
    "招生简章", "招生计划", "校考成绩", "专业级差", "选科", "梯度", "冲稳保", "报考", "报志愿",
]
CHITCHAT_KEYWORDS = [
    "你好", "您好", "在吗", "谢谢", "再见", "天气", "笑话", "你是谁", "讲个", "无聊", "吃了吗",
]


def rule_intent(query: str) -> tuple[bool, str, float]:
    """关键词规则判定，返回 (是否相关, 理由, 置信度)。"""
    text = (query or "").strip()
    if not text:
        return False, "空输入", 0.3
    hits = [word for word in RELATED_KEYWORDS if word in text]
    if hits:
        year_hit = re.search(r"20\d{2}\s*年?", text)
        reason = f"命中志愿填报关键词：{'、'.join(hits[:4])}"
        if year_hit:
            reason += f"（含年份 {year_hit.group(0)}）"
        return True, reason, min(0.95, 0.7 + 0.05 * len(hits))
    if any(word in text for word in CHITCHAT_KEYWORDS) and len(text) <= 20:
        return False, "属于问候或闲聊", 0.8
    # 与艺考无关的短句（如「今天心情不好」）交给模型判断，规则给弱相关
    return False, "未命中志愿填报关键词", 0.5


# --------------------------------------------------------------------------- #
# 规则兜底：区分「求推荐」与「政策/规则咨询」
# --------------------------------------------------------------------------- #
RECOMMEND_HINTS = (
    "推荐", "帮我选", "帮我挑", "帮我筛", "选校", "择校", "选几所", "挑几所", "筛几所",
    "哪些学校", "哪些院校", "什么学校", "什么院校", "哪些大学", "什么大学",
    "哪个学校", "哪个院校", "冲稳保", "排一下", "排一版", "重排", "重新排",
    "再排", "换一版", "换一批", "补充几所", "加几所", "志愿方案", "志愿表",
    "报志愿", "填报志愿", "怎么填志愿", "报考哪些学校", "报哪些学校", "帮我排",
    "适合我的学校", "选大学",
)
CONSULT_HINTS = (
    "怎么折算", "如何折算", "折算公式", "折算方法", "折算比例", "计算公式", "怎么计算",
    "怎么算", "如何算", "各占多少", "占多少", "比例", "公式", "是什么", "什么是",
    "什么意思", "怎么理解", "如何理解", "怎么解释", "需要什么条件", "有什么条件",
    "什么条件", "有哪些要求", "有什么要求", "怎么填", "如何填", "有哪些批次",
    "平行志愿", "征集志愿", "投档规则", "录取规则", "多少分能上", "分数线是多少",
    "录取分数线", "政策", "规则", "区别", "哪个好", "哪个更好", "怎么选专业",
    "选哪个专业", "好就业", "就业前景", "就业方向", "学什么", "怎么选",
    "录取概率", "能不能上", "能上本科", "能报本科", "能上吗", "能报吗",
    "有机会", "有希望", "录取机会", "能不能被录取", "能被录取", "稳不稳",
    "机会大吗", "需要多少分", "多少分", "考什么",
)
#: 明确否定推荐 / 只问规则的说法（优先于“推荐”等肯定词）
_NEGATE_RECOMMEND_RE = re.compile(
    r"(?:不要|不用|不需要|无需|用不着|不想|不想要|不再|别)"
    r"[^。！？；\n]{0,12}(?:推荐|冲稳保|志愿方案|志愿表|院校推荐|学校推荐|卡片|排|院校|学校)"
)
_ONLY_CONSULT_RE = re.compile(
    r"(?:只|仅)(?:想|需要|要|关心)?(?:知道|了解|问|看|讲|聊)"
    r"[^。！？；\n]{0,20}(?:规则|政策|折算|条件|要求|是什么|怎么|多少|区别|流程)"
)
#: 转折后仍有明确的推荐动作，如“不要推荐保底，只推荐冲”
_CONTRAST_RECOMMEND_RE = re.compile(
    r"(?:但|但是|不过|只|仅|还是|仍然|依然)[^。！？；\n]{0,6}"
    r"(?:推荐|要|想要|只要)[^。！？；\n]{0,10}(?:冲|稳|保|院校|学校|专业组)"
)
#: 指代上一轮推荐的表达
_CONTEXT_REF_RE = re.compile(
    r"(?:上面|上述|刚才|刚刚|前面|之前)[^。！？；\n]{0,8}(?:推荐|院校|学校|大学|专业组)"
    r"|(?:这些|那些)(?:院校|学校|大学|专业组)|其中|刚(?:才)?推荐|你推荐"
)
#: 基于上一轮卡片要求重新生成/调整推荐的动作
_FOLLOWUP_ACTION_RE = re.compile(
    r"重排|重新排|再排|换一版|换一批|换几所|再推荐|再给我|补充几所|加几所|重新推荐"
    r"|调整.{0,4}梯度|再来一版|重新给|重新选|再筛"
)
#: 日常闲聊 / 情绪倾诉线索（没有明确办事诉求时优先聊天，平衡推荐与陪伴）
_CHITCHAT_CUES = (
    "好难", "好累", "累了", "压力", "焦虑", "难过", "心情", "烦", "崩溃",
    "想哭", "哭了", "呜呜", "不开心", "开心", "高兴", "加油", "安慰",
    "emo", "摆烂", "迷茫", "没动力", "陪我聊", "聊聊天",
)
#: 规则层无法确定时调用 LLM 分类器的最低置信度
ROUTER_CONFIDENCE_THRESHOLD = 0.8
_CATEGORY_ALIASES = (
    ("美术与设计类", ("美术与设计类", "美术类", "美术")),
    ("音乐类", ("音乐类", "音乐")),
    ("舞蹈类", ("舞蹈类", "舞蹈")),
    ("表(导)演类", ("表(导)演类", "表导类", "表演类", "表演", "导演", "编导")),
    ("播音与主持类", ("播音与主持类", "播音", "主持")),
    ("书法类", ("书法类", "书法")),
)
_SCORE_HINT_RE = re.compile(r"(?<!\d)\d{2,3}(?!\d)")



def _route_decision(
    mode: str, confidence: float, signals: Sequence[str], *, source: str
) -> Dict[str, Any]:
    return {
        "response_mode": mode,
        "confidence": float(confidence),
        "signals": list(signals),
        "source": source,
    }


def rule_route_decision(
    query: str,
    category: str = "",
    *,
    previous_response_mode: str = "",
    previous_has_recommendations: bool = False,
) -> Dict[str, Any]:
    """规则路由（P1）：返回 response_mode/confidence/signals/source。

    高置信度规则直接给出 recommend/consult/followup；无法确定时返回
    response_mode=clarify、confidence=0.0、signals=[uncertain]，由 intent
    调用 LLM 分类器（若最终仍低置信度则落到 clarify 追问）。

    规则顺序：
      1. 否定推荐 / 只问规则 → consult
      2. 转折后明确推荐 → recommend
      3. 上一轮有推荐卡片时的上下文继承：
         - 重排/再推荐/换一版 → recommend
         - 指代上一轮卡片（这些院校/上面的推荐/其中…）→ followup
      4. 明确推荐词 → recommend
      5. 明确咨询词 → consult
      6. 无上下文却使用指代 → 不猜，交给 LLM/澄清
      7. 意图分类兜底（政策/折算/专业选择→consult；院校推荐/志愿填报→recommend）
      8. 仍无法判断 → clarify（低置信度，后续追问）
    """
    text = (query or "").strip()
    if not text:
        return _route_decision("clarify", 0.2, ["empty_query"], source="rule")

    if _CONTRAST_RECOMMEND_RE.search(text):
        return _route_decision(
            "recommend", 0.9, ["contrast_recommend"], source="rule"
        )
    if _NEGATE_RECOMMEND_RE.search(text) or _ONLY_CONSULT_RE.search(text):
        return _route_decision(
            "consult", 0.95, ["negate_or_only_consult"], source="rule"
        )

    # 上下文继承优先于泛化的“推荐”关键词，避免“上面推荐里哪所…”被当成再次推荐
    if previous_has_recommendations:
        if _FOLLOWUP_ACTION_RE.search(text):
            return _route_decision(
                "recommend", 0.9, ["context_recommend_action"], source="context"
            )
        if _CONTEXT_REF_RE.search(text):
            return _route_decision(
                "followup", 0.88, ["context_followup"], source="context"
            )
    elif _CONTEXT_REF_RE.search(text):
        # 没有上一轮卡片却出现“重排/上面的推荐”：如果是明确动作仍按推荐；
        # 仅指代（“这些院校的学费”）才交给 LLM/澄清。
        if _FOLLOWUP_ACTION_RE.search(text):
            return _route_decision(
                "recommend", 0.85, ["followup_action_no_context"], source="rule"
            )
        return _route_decision(
            "clarify", 0.0, ["reference_without_context"], source="rule"
        )

    recommend_hits = [keyword for keyword in RECOMMEND_HINTS if keyword in text]
    consult_hits = [keyword for keyword in CONSULT_HINTS if keyword in text]
    if recommend_hits:
        return _route_decision(
            "recommend", 0.9, ["recommend_hint"] + recommend_hits[:3], source="rule"
        )
    if consult_hits:
        return _route_decision(
            "consult", 0.9, ["consult_hint"] + consult_hits[:3], source="rule"
        )
    if category == "闲聊":
        return _route_decision("chitchat", 0.9, ["chitchat_category"], source="rule")
    if any(cue in text for cue in _CHITCHAT_CUES):
        # 没有明确办事诉求的情绪/日常表达 → 先聊天共情，不强行进入推荐或澄清
        return _route_decision("chitchat", 0.8, ["chitchat_cue"], source="rule")
    if category in {"政策咨询", "分数折算", "专业选择"}:
        return _route_decision(
            "consult", 0.8, [f"consult_category:{category}"], source="rule"
        )
    if category in {"院校推荐", "志愿填报"}:
        # 仅靠意图分类不足以直接推卡片（如“只给分数/帮我看看”）；低置信度交给
        # LLM 路由分类器再确认。这里先返回 clarify 占位，避免规则层误判成已确定推荐。
        return _route_decision(
            "clarify", 0.7, [f"recommend_category_tentative:{category}"], source="rule"
        )
    signals = ["uncertain"]
    if previous_response_mode:
        signals.append(f"previous_mode:{previous_response_mode}")
    return _route_decision("clarify", 0.0, signals, source="rule")


def _rule_consult_profile(query: str) -> Dict[str, str]:
    """从咨询类问题里规则提取省份/科类，避免为了这点信息白等一次画像模型。"""
    text = query or ""
    result: Dict[str, str] = {}
    for province in supported_provinces():
        if province and province in text:
            result["province"] = province
            break
    for category, aliases in _CATEGORY_ALIASES:
        if any(alias in text for alias in aliases):
            result["category"] = category
            break
    return result


def _profile_core_complete(profile: Dict[str, Any]) -> bool:
    """画像是否已具备「省份 + 科类 + 可计算综合分」的核心字段。"""
    province = str(profile.get("province") or "").strip()
    category = str(profile.get("category") or "").strip()
    if not province or not category:
        return False
    if profile.get("comprehensive_score") not in (None, ""):
        return True
    return (
        profile.get("culture_score") not in (None, "", 0)
        and profile.get("province_score") not in (None, "", 0)
    )


def _profile_needs_llm(profile: Dict[str, Any], query: str) -> bool:
    """规则优先：核心画像已齐、且本次输入没有明显分数/位次冲突时不再调模型。"""
    if not _profile_core_complete(profile):
        return True
    text = query or ""
    score_hints = re.findall(
        r"(?:文化课?|统考|联考|专业|综合(?:成绩|分)?)\s*(?:成绩|分)?\s*[是为：:=]?\s*(\d{2,3}(?:\.\d+)?)",
        text,
    )
    if score_hints:
        known: set[float] = set()
        for key in ("culture_score", "province_score", "comprehensive_score"):
            try:
                value = profile.get(key)
                if value not in (None, ""):
                    known.add(round(float(value), 1))
            except (TypeError, ValueError):
                continue
        if any(round(float(value), 1) not in known for value in score_hints):
            return True
    rank_match = re.search(r"(?:位次|排名)[^\d]{0,6}(\d{1,6})", text)
    if rank_match:
        try:
            current_rank = int(profile.get("province_rank"))
        except (TypeError, ValueError):
            current_rank = None
        if current_rank != int(rank_match.group(1)):
            return True
    return False


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #
_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json(text: str) -> Optional[Dict[str, Any]]:
    """从模型输出里稳健地取出 JSON 对象（容忍 ``` 围栏与前后废话）。"""
    if not text:
        return None
    candidates: List[str] = []
    for match in _JSON_BLOCK_RE.findall(text):
        candidates.append(match)
    candidates.append(text)
    # 再尝试截取最外层花括号
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        candidate = candidate.strip()
        if not candidate:
            continue
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _as_list(value: Any) -> List[Any]:
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, (tuple, set)):
        return list(value)
    return [value]


def _clean_str_list(value: Any, limit: int = 6) -> List[str]:
    items: List[str] = []
    for item in _as_list(value):
        if isinstance(item, dict):
            item = item.get("query") or item.get("question") or item.get("text") or ""
        text = str(item or "").strip()
        if text and text not in items:
            items.append(text)
    return items[:limit]


def _reliability_of(domain: str, source_type: str) -> str:
    domain = (domain or "").lower()
    if source_type == "local":
        return "高"  # 本地知识库为人工整理的政策与规则文件
    if domain.endswith(".gov.cn") or domain.endswith(".edu.cn") or "zsb" in domain or "jyt" in domain:
        return "高"
    if any(key in domain for key in ("gaokao", "eol.cn", "people.com.cn", "xinhuanet", "chinanews")):
        return "中"
    return "低"


_EVIDENCE_NEGATIVE_KEYWORDS = (
    "停招", "停止招生", "不再招生", "取消招生", "撤销", "未招生",
    "无招生计划", "不招生", "退出招生", "停办",
)
_EVIDENCE_CONFLICT_KEYWORDS = ("不一致", "冲突", "存疑", "待核实", "有误", "错误", "矛盾")


def _evidence_hits_for_school(
    school: str, evidence_pool: Sequence[Dict[str, Any]]
) -> tuple[str, str]:
    """在整合证据里查找与某院校相关的风险/存疑提示。

    返回 (negative_note, conflict_note)。低可靠性来源的负面信息只作为存疑提示，
    不直接移除院校卡片。
    """
    school = str(school or "").strip()
    if len(school) < 3 or not evidence_pool:
        return "", ""
    negative = ""
    conflict = ""
    for evidence in evidence_pool:
        if not isinstance(evidence, dict):
            continue
        haystack = " ".join(
            str(evidence.get(key) or "")
            for key in ("title", "claim", "note", "summary", "snippet")
        )
        if school not in haystack:
            continue
        claim = str(
            evidence.get("claim") or evidence.get("title") or evidence.get("snippet") or ""
        )[:160]
        reliability = str(evidence.get("reliability") or "未知")
        if any(keyword in haystack for keyword in _EVIDENCE_NEGATIVE_KEYWORDS):
            if reliability == "低":
                conflict = conflict or claim
            else:
                negative = negative or claim
        elif any(keyword in haystack for keyword in _EVIDENCE_CONFLICT_KEYWORDS):
            conflict = conflict or claim
    return negative, conflict


def _format_records_for_prompt(records: Sequence[Dict[str, Any]]) -> str:
    lines: List[str] = []
    for record in records:
        lines.append(
            f"[{record['source_id']}] 标题：{record.get('title', '')}\n"
            f"    链接：{record.get('url') or record.get('doc_id') or ''}\n"
            f"    摘要：{str(record.get('snippet') or '')[:500]}"
        )
    return "\n".join(lines) if lines else "（无）"


def _format_evidence_for_prompt(evidence: Sequence[Dict[str, Any]]) -> str:
    lines: List[str] = []
    for item in evidence:
        points = "；".join(_clean_str_list(item.get("key_points"), 4))
        lines.append(
            f"- {item.get('source_id')}｜可靠性：{item.get('reliability', '未知')}"
            f"｜相关度：{item.get('relevance', '')}\n  要点：{points or item.get('summary', '')}"
        )
    return "\n".join(lines) if lines else "（无）"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class VolunteerNodes:
    """节点集合：持有配置与依赖（记忆、RAG、模型缓存）。"""

    def __init__(
        self,
        config: AppConfig,
        *,
        memory: Any = None,
        rag: Optional[RAGSystem] = None,
        llm_factory: Callable[..., Any] = build_chat_model,
    ) -> None:
        self.config = config
        self.memory = memory
        self.rag = rag
        self._llm_factory = llm_factory
        self._models: Dict[str, Any] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 基础
    def _llm(self, task: str, temperature: float = 0.2) -> Any:
        """按任务缓存模型实例（ChatTongyi 构造有一定开销）。"""
        key = f"{task}:{temperature}"
        with self._lock:
            if key not in self._models:
                self._models[key] = self._llm_factory(self.config, task=task, temperature=temperature)
            return self._models[key]

    def _call(
        self, task: str, user_prompt: str, *, temperature: float = 0.2
    ) -> tuple[Optional[Dict[str, Any]], str]:
        """调用模型并尝试解析 JSON。返回 (payload, raw_text)。"""
        try:
            model = self._llm(task, temperature)
            raw = invoke_text(model, task_prompt(task), user_prompt, retries=self.config.llm_max_retries)
        except LLMError as exc:
            logger.warning("节点 %s 模型调用失败，使用规则兜底：%s", task, exc)
            return None, ""
        except Exception as exc:  # noqa: BLE001
            logger.warning("节点 %s 模型调用异常，使用规则兜底：%s: %s", task, type(exc).__name__, exc)
            return None, ""
        return extract_json(raw), raw

    def _emit(self, config: Optional[RunnableConfig], event: Dict[str, Any]) -> None:
        """把事件推给 SSE 消费者（优先取本次运行的 config，其次取线程本地兜底）。"""
        callback = None
        if config:
            try:
                callback = (config.get("configurable") or {}).get("emit")
            except Exception:  # noqa: BLE001
                callback = None
        if not callable(callback):
            callback = getattr(_EMIT_LOCAL, "callback", None)
        if not callable(callback):
            return
        try:
            callback(event)
        except Exception as exc:  # noqa: BLE001
            logger.debug("事件推送失败（不影响主流程）：%s", exc)

    def _phase(
        self, config: Optional[RunnableConfig], node: str, message: str, **extra: Any
    ) -> None:
        index = NODE_ORDER.index(node) + 1 if node in NODE_ORDER else 0
        self._emit(
            config,
            {
                "type": "phase",
                "node": node,
                "message": message,
                "label": NODE_LABELS.get(node, node),
                "index": index,
                "total": len(NODE_ORDER),
                **extra,
            },
        )

    def _memory_context(self, state: VolunteerState) -> str:
        if not self.config.enable_memory or self.memory is None:
            return str(state.get("memory_context") or "")
        user_id = str(state.get("user_id") or self.config.user_id)
        thread_id = str(state.get("thread_id") or self.config.thread_id)
        tenant_id = str(state.get("tenant_id") or self.config.tenant_id)
        try:
            return self.memory.build_personalized_prompt_context(
                user_id=user_id,
                thread_id=thread_id,
                query=str(state.get("query") or ""),
                tenant_id=tenant_id,
                max_memories=self.config.memory_top_k,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("记忆上下文构建失败：%s", exc)
            return str(state.get("memory_context") or "")

    def _rag_filter_kwargs(self, state: VolunteerState) -> Dict[str, Any]:
        """从画像与问题里提取 RAG 元数据过滤条件。

        省份/科类来自画像；年份优先取用户明确提到的年份，否则取数据主年。
        语义是「宽松过滤」（见 RAGSystem.search）：通用文档（无该字段或标「全国」）
        不受影响，只过滤掉确实属于其他省份/科类/年份的官方数据。
        """
        profile = state.get("profile") or {}
        query = str(state.get("query") or "")
        province = str(profile.get("province") or "").strip() or None
        category = str(profile.get("category") or "").strip() or None
        year: Optional[int] = None
        match = re.search(r"(20\d{2})\s*年?", query)
        if match:
            try:
                year = int(match.group(1))
            except ValueError:
                year = None
        if year is None:
            try:
                db = self.config.scores_db_file if hasattr(self.config, "scores_db_file") else None
                year = get_primary_year(db_path=db)
            except Exception as exc:  # noqa: BLE001
                logger.warning("读取主年失败，RAG 检索不按年过滤：%s", exc)
                year = None
        return {"province": province, "category": category, "year": year}

    def _classify_response_mode(
        self,
        query: str,
        state: VolunteerState,
        rule_decision: Dict[str, Any],
    ) -> Dict[str, Any]:
        """规则无法确定时调用小模型做结构化分类；低置信度一律落 clarify。"""
        previous_mode = str(state.get("previous_response_mode") or "") or "无"
        previous_has = bool(state.get("previous_has_recommendations"))
        previous_recs = state.get("previous_recommendations") or {}
        college_names: List[str] = []
        if isinstance(previous_recs, dict):
            for bucket in ("chong", "wen", "bao"):
                for item in (previous_recs.get(bucket) or [])[:3]:
                    name = str((item or {}).get("college") or "").strip()
                    if name and name not in college_names:
                        college_names.append(name)
        prompt = (
            f"用户输入：{query}\n"
            f"上一轮助手模式：{previous_mode}\n"
            f"上一轮是否有推荐卡片：{'true' if previous_has else 'false'}\n"
            f"最近推荐院校：{('、'.join(college_names[:8]) or '（无）')}\n"
            f"规则引擎信号：{', '.join(rule_decision.get('signals') or []) or '（无）'}\n"
            "请按系统要求输出 JSON。"
        )
        payload, _raw = self._call("route", prompt, temperature=0.0)
        payload = payload if isinstance(payload, dict) else {}
        mode = str(payload.get("response_mode") or payload.get("mode") or "").strip()
        try:
            confidence = max(0.0, min(1.0, float(payload.get("confidence", 0.0))))
        except (TypeError, ValueError):
            confidence = 0.0
        signals: List[str] = ["llm"]
        if not mode:
            signals.append("missing_mode")
            return _route_decision("clarify", 0.0, signals, source="llm")
        if mode not in {"recommend", "consult", "followup", "clarify", "chitchat"}:
            signals.append(f"invalid_mode:{mode}")
            return _route_decision("clarify", 0.0, signals, source="llm")
        if payload.get("negates_recommend") and mode != "followup":
            signals.append("llm_negates_recommend")
            mode = "consult"
        if mode == "followup" and not previous_has:
            signals.append("followup_without_cards")
            mode = "clarify"
            confidence = min(confidence, 0.5)
        if mode == "clarify":
            signals.append(f"clarify_mode:{confidence:.2f}")
        elif confidence < ROUTER_CONFIDENCE_THRESHOLD:
            signals.append(f"low_confidence:{confidence:.2f}")
            mode = "clarify"
        signals.extend(
            [
                f"explicit_recommend={bool(payload.get('explicit_recommend'))}",
                f"knowledge_question={bool(payload.get('knowledge_question'))}",
                f"references_previous={bool(payload.get('references_previous'))}",
            ]
        )
        if payload.get("reason"):
            signals.append(f"reason:{str(payload.get('reason'))[:80]}")
        return _route_decision(mode, confidence, signals, source="llm")

    # ================================================================== 1. 意图
    def intent(self, state: VolunteerState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
        """判断输入是否与艺术生志愿填报相关。"""
        query = str(state.get("query") or "").strip()
        self._phase(config, "intent", "正在判断问题类型…")
        rule_related, rule_reason, rule_confidence = rule_intent(query)

        # 规则高置信时直接采用规则结果，避免意图判断这一层再等一次模型往返
        if rule_confidence >= 0.8:
            payload: Dict[str, Any] = {}
        else:
            payload, _raw = self._call(
                "intent",
                f"用户输入：{query}\n规则引擎初判：{'相关' if rule_related else '不相关'}（{rule_reason}）\n"
                f"请按要求输出 JSON。",
                temperature=0.0,
            )
            payload = payload or {}
        related = payload.get("related")
        related = rule_related if related is None else bool(related)
        reason = str(payload.get("reason") or rule_reason)
        category = str(payload.get("category") or ("志愿填报" if related else "闲聊"))
        try:
            confidence = float(payload.get("confidence", rule_confidence))
        except (TypeError, ValueError):
            confidence = rule_confidence

        if not related:
            route = "chitchat"
            route_decision = _route_decision(
                "chitchat", 0.95, ["not_related"], source="rule"
            )
        else:
            route = "volunteer"
            route_decision = rule_route_decision(
                query,
                category,
                previous_response_mode=str(state.get("previous_response_mode") or ""),
                previous_has_recommendations=bool(state.get("previous_has_recommendations")),
            )
            if float(route_decision.get("confidence", 0.0)) < ROUTER_CONFIDENCE_THRESHOLD:
                route_decision = self._classify_response_mode(query, state, route_decision)
        response_mode = str(route_decision["response_mode"])
        if response_mode == "chitchat":
            route = "chitchat"
            category = "闲聊"
        elif related and response_mode in {"consult", "clarify", "followup"} and category in {"志愿填报", "院校推荐"}:
            if response_mode == "consult":
                category = (
                    "分数折算"
                    if any(keyword in query for keyword in ("折算", "综合分", "公式", "占比", "各占"))
                    else "政策咨询"
                )
            elif response_mode == "followup":
                category = "追问"
            else:
                category = "待确认"
        logger.info(
            "意图判定 route=%s category=%s response_mode=%s router_source=%s "
            "router_confidence=%s router_signals=%s reason=%s",
            route,
            category,
            response_mode,
            route_decision["source"],
            route_decision["confidence"],
            route_decision["signals"],
            reason,
        )
        route_record = {
            "route": route,
            "category": category,
            "response_mode": response_mode,
            "router_source": route_decision["source"],
            "router_confidence": route_decision["confidence"],
            "router_signals": route_decision["signals"],
            "previous_response_mode": str(state.get("previous_response_mode") or ""),
            "previous_has_recommendations": bool(
                state.get("previous_has_recommendations")
            ),
            "query_hash": hashlib.sha256(query.encode("utf-8")).hexdigest()[:12],
            "query_len": len(query),
        }
        append_route_decision(route_record)
        logger.info("router_decision %s", json.dumps(route_record, ensure_ascii=False))
        self._emit(
            config,
            {
                "type": "route",
                "route": route,
                "category": category,
                "reason": reason,
                "response_mode": response_mode,
                "router_source": route_decision["source"],
                "router_confidence": route_decision["confidence"],
                "router_signals": route_decision["signals"],
            },
        )
        return {
            "route": route,
            "intent_category": category,
            "intent_reason": reason,
            "intent_confidence": max(0.0, min(1.0, confidence)),
            "response_mode": response_mode,
            "router_confidence": float(route_decision["confidence"]),
            "router_source": str(route_decision["source"]),
            "router_signals": list(route_decision["signals"]),
            "messages": [HumanMessage(content=query)] if query else [],
            "phase": "intent_done",
        }

    # ================================================================== 1.5 澄清
    def clarify(self, state: VolunteerState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
        """意图不明确时先问一句：不生成卡片、不进入检索。"""
        self._phase(config, "clarify", "正在确认你的需求…")
        answer = (
            "你是想让我按你的分数推荐院校，还是想先了解政策/折算规则？"
            "直接回复其中一种，我再继续。"
        )
        questions = ["请按我的分数推荐院校", "先讲政策/折算规则"]
        return {
            "answer": answer,
            "answer_markdown": answer,
            "draft": answer,
            "messages": [AIMessage(content=answer)],
            "follow_up_questions": questions,
            "response_mode": "clarify",
            "recommendations": {"chong": [], "wen": [], "bao": []},
            "phase": "clarify_done",
        }

    # ================================================================== 2. 闲聊
    def chitchat(self, state: VolunteerState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
        """不相关输入的普通对话：先检索一次本地知识库，命中的内容一并给模型参考。"""
        query = str(state.get("query") or "")
        self._phase(config, "chitchat", "正在回复…")
        memory_context = self._memory_context(state)

        # ★ 即使意图判为不相关，也先检索一次本地知识库，让模型能基于知识库作答
        #   闲聊场景用关键词检索（跳过向量化），避免等待可能较慢的向量化服务
        rag_context = ""
        if self.rag is not None:
            try:
                records, _stats = knowledge_base_search(
                    query, self.config, rag=self.rag, limit=3, use_embedding=False
                )
                if records:
                    lines = [
                        f"- {r['title']}：{str(r.get('snippet') or '')[:300]}"
                        for r in records
                    ]
                    rag_context = (
                        "【本地知识库检索结果（仅供参考，若与用户问题无关可忽略）】\n"
                        + "\n".join(lines)
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("闲聊前本地知识库检索失败：%s", exc)

        parts = [p for p in (memory_context, rag_context) if p]
        prompt = "\n\n".join(parts) + f"\n\n用户说：{query}" if parts else f"用户说：{query}"
        answer = ""
        try:
            model = self._llm("chitchat", 0.6)
            answer = invoke_text(model, task_prompt("chitchat"), prompt)
        except Exception as exc:  # noqa: BLE001
            logger.warning("闲聊回复生成失败：%s", exc)
        if not answer:
            answer = (
                "你好，我是鲸导师。随时可以聊，也随时可以把你的省份、科类、文化课与统考成绩告诉我，"
                "我帮你把志愿梯度排一版。"
            )
        answer = strip_citation_markers(answer).strip()
        return {
            "answer": answer,
            "answer_markdown": answer,
            "messages": [AIMessage(content=answer)],
            "phase": "chitchat_done",
        }

    # ================================================================== 3. 画像
    def profile(self, state: VolunteerState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
        """抽取/合并考生画像。"""
        self._phase(config, "profile", "正在整理考生画像…")
        query = str(state.get("query") or "")
        user_id = str(state.get("user_id") or self.config.user_id)
        tenant_id = str(state.get("tenant_id") or self.config.tenant_id)

        merged: Dict[str, Any] = {}
        # 1) 长期记忆里的历史画像
        if self.config.enable_memory and self.memory is not None:
            try:
                stored = self.memory.get_user_profile(user_id, tenant_id=tenant_id) or {}
                merged.update({key: value for key, value in stored.items() if value not in (None, "", [], {})})
            except Exception as exc:  # noqa: BLE001
                logger.warning("读取历史画像失败：%s", exc)
        # 2) 本次请求显式传入的画像（优先级更高）
        request_profile = state.get("request_profile") or {}
        if isinstance(request_profile, dict):
            merged.update({key: value for key, value in request_profile.items() if value not in (None, "")})

        # 咨询 / 追问模式都不需要为了推荐去补全分数画像
        consult_mode = str(state.get("response_mode") or "consult") in {"consult", "followup"}
        if consult_mode:
            for key, value in _rule_consult_profile(query).items():
                if not merged.get(key):
                    merged[key] = value

        # 3) 规则优先：核心字段已齐且输入无冲突时，直接使用合并后的画像，不调用模型
        #    咨询类问题只需要省份/科类；若查询不带分数，没必要为了补分数等一次画像模型
        skip_profile_llm = (
            consult_mode
            and bool(merged.get("province"))
            and bool(merged.get("category"))
            and not _SCORE_HINT_RE.search(query)
        )
        payload: Dict[str, Any] = {}
        if not skip_profile_llm and _profile_needs_llm(merged, query):
            payload, _raw = self._call(
                "profile",
                "已有画像（JSON）：\n"
                f"{json.dumps(merged, ensure_ascii=False)}\n\n"
                f"用户本次输入：{query}\n\n"
                f"对话与记忆摘要：\n{self._memory_context(state) or '（无）'}\n\n"
                "请输出合并后的画像 JSON。",
                temperature=0.1,
            )
            payload = payload or {}
            extracted = payload.get("profile") if isinstance(payload.get("profile"), dict) else {}
            for key, value in extracted.items():
                if value in (None, "", [], {}):
                    continue
                if isinstance(value, list) and isinstance(merged.get(key), list):
                    merged[key] = list(dict.fromkeys([*merged[key], *[str(v) for v in value]]))
                else:
                    merged[key] = value

        # 3.5) 本次请求**显式传入**的字段优先级最高：
        #      模型抽取（尤其离线 Mock）可能覆盖掉用户明确给出的值（如省份），必须再盖回来
        if isinstance(request_profile, dict):
            for key, value in request_profile.items():
                if value not in (None, "", [], {}):
                    merged[key] = value

        # 4) 有文化分与统考分但没有综合分时，补一个可解释的估算
        #    传 province/category，用该省官方公式（如湖南 = 文化×30% + 专业×70%）
        try:
            culture = float(merged.get("culture_score") or 0)
            province_score = float(merged.get("province_score") or 0)
            if culture and province_score and not merged.get("comprehensive_score"):
                merged["comprehensive_estimate"] = estimate_comprehensive_score(
                    culture,
                    province_score,
                    province=str(merged.get("province") or "") or None,
                    category=str(merged.get("category") or "") or None,
                )
        except (TypeError, ValueError):
            pass

        # 4.5) 位次补全：统考位次 + 综合分位次；只写位次数字，不写来源/模拟标记
        #      （综合分一分段当前仍是模拟数据；后续真实数据补齐后直接替换即可）
        for stale_key in (
            "province_rank_source",
            "province_rank_is_simulated",
            "comprehensive_rank_source",
            "comprehensive_rank_is_simulated",
        ):
            merged.pop(stale_key, None)
        try:
            db = self.config.resolve_path(self.config.scores_db_path)
            p_province = str(merged.get("province") or "").strip() or None
            p_category = str(merged.get("category") or "").strip() or None
            if p_province and p_category:
                if (
                    merged.get("province_rank") in (None, "", 0)
                    and merged.get("province_score") not in (None, "")
                ):
                    official = lookup_score_rank(
                        float(merged.get("province_score") or 0),
                        exam_type="province_exam",
                        province=p_province,
                        category=p_category,
                        db_path=db,
                    )
                    if official and not official.get("is_simulated"):
                        merged["province_rank"] = official["rank"]
                comp_value = merged.get("comprehensive_score")
                if comp_value in (None, ""):
                    est2 = merged.get("comprehensive_estimate") or {}
                    if est2 and not est2.get("deprecated"):
                        comp_value = est2.get("comprehensive_score")
                if comp_value not in (None, ""):
                    comp_rank = lookup_score_rank(
                        float(comp_value),
                        exam_type="comprehensive",
                        province=p_province,
                        category=p_category,
                        db_path=db,
                    )
                    if comp_rank:
                        merged["comprehensive_rank"] = comp_rank["rank"]
        except (TypeError, ValueError) as exc:
            logger.debug("位次补全失败：%s", exc)

        if consult_mode:
            # 咨询类问题不追问分数，只补省份/科类
            missing = [
                field
                for field, key in (
                    ("省份", "province"),
                    ("科类", "category"),
                )
                if merged.get(key) in (None, "", [], {})
            ]
            questions: List[str] = []
            if missing:
                questions = [f"请补充你的{'、'.join(missing)}，我才能给出对应的折算/政策口径。"]
        else:
            missing = _clean_str_list(payload.get("missing"), 5)
            if not missing:
                missing = [
                    field
                    for field, key in (
                        ("省份", "province"),
                        ("科类", "category"),
                        ("文化课成绩", "culture_score"),
                    )
                    if merged.get(key) in (None, "", [], {})
                ]
            questions = _clean_str_list(payload.get("questions"), 3)
            if not questions:
                questions = [f"请补充你的{field}，这样推荐会更准。" for field in missing[:3]]

        if self.config.enable_memory and self.memory is not None and merged:
            try:
                self.memory.save_user_profile(user_id, merged, tenant_id=tenant_id, merge=True)
            except Exception as exc:  # noqa: BLE001
                logger.warning("保存考生画像失败：%s", exc)

        self._emit(
            config,
            {"type": "profile", "profile": merged, "missing": missing, "questions": questions},
        )
        return {
            "profile": merged,
            "profile_missing": missing,
            "follow_up_questions": questions,
            "phase": "profile_done",
        }

    # ================================================================== 4. 规划
    def plan(self, state: VolunteerState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
        """生成 web / local 两路检索计划（规则版，不调用 LLM）。"""
        self._phase(config, "plan", "正在制定检索计划…")
        query = str(state.get("query") or "")
        profile = state.get("profile") or {}
        queries = default_search_plan(profile, query)

        # 每路最多 3 条，总体最多 5 条
        limited: List[Dict[str, Any]] = []
        counters = {"web": 0, "local": 0}
        for item in queries:
            if not isinstance(item, dict):
                continue
            channel = str(item.get("channel") or "").strip().lower()
            text = str(item.get("query") or "").strip()
            if channel not in {"web", "local"} or not text:
                continue
            if len(limited) >= 5 or counters[channel] >= 3:
                continue
            counters[channel] += 1
            limited.append(
                {
                    "channel": channel,
                    "query": text,
                    "reason": str(item.get("reason") or "")[:80],
                }
            )

        analysis = "按「先规则、后分数」的顺序检索。"
        return {
            "plan": analysis,
            "analysis": analysis,
            "search_plan": limited,
            "phase": "plan_done",
        }

    # ================================================================== 5. 联网检索
    def web_search(self, state: VolunteerState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
        """联网检索并整成结构化证据。"""
        self._phase(config, "web_search", "正在联网检索…")
        iteration = int(state.get("iteration") or 0)
        queries = self._queries_for(state, "web", iteration)
        previous = list(state.get("web_evidence") or [])
        trace: List[Dict[str, Any]] = list(state.get("web_search_trace") or [])
        stats = dict(state.get("retrieval_stats") or {})
        new_evidence: List[Dict[str, Any]] = []
        total_hits = 0

        def _fetch_web(item: Dict[str, Any]) -> tuple[str, List[Dict[str, Any]], Dict[str, Any]]:
            text = str(item.get("query") or "")
            try:
                records, search_stats = web_search(text, self.config)
                return text, records or [], search_stats or {}
            except Exception as exc:  # noqa: BLE001
                logger.warning("联网检索异常 query=%s：%s", text, exc)
                return text, [], {"ok": False, "hits": 0, "error": str(exc)}

        results = self._run_parallel(queries, _fetch_web)
        for q_index, (item, (text, records, search_stats)) in enumerate(
            zip(queries, results), start=1
        ):
            total_hits += int(search_stats.get("hits") or 0)
            trace.append({"query": text, "reason": item.get("reason", ""), **search_stats})
            if not records:
                continue
            raw_records = [
                {
                    "source_id": f"WEB{iteration + 1}_{q_index}-{r_index}",
                    "title": record.get("title", ""),
                    "url": record.get("url", ""),
                    "domain": record.get("domain", ""),
                    "snippet": record.get("snippet", ""),
                    "source_type": "web",
                    "published_at": record.get("published_at", ""),
                }
                for r_index, record in enumerate(records, start=1)
            ]
            new_evidence.extend(
                self._summarize_records(raw_records, "evidence", config, str(state.get("query") or ""))
            )

        merged = merge_unique([*previous, *new_evidence])
        stats.update(
            {
                "iteration": iteration,
                "web_queries": [str(item.get("query") or "") for item in queries],
                "web_hits": total_hits,
                "web_evidence": len(merged),
            }
        )
        self._emit(
            config,
            {
                "type": "sources",
                "channel": "web",
                "sources": [self._public_source(item) for item in new_evidence],
            },
        )
        return {
            "web_evidence": merged,
            "web_search_trace": trace,
            "retrieval_stats": stats,
            "phase": "web_search_done",
        }

    # ================================================================== 6. 本地检索
    def local_rag(self, state: VolunteerState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
        """本地知识库检索并整成结构化证据。"""
        self._phase(config, "local_rag", "正在检索本地知识库…")
        iteration = int(state.get("iteration") or 0)
        queries = self._queries_for(state, "local", iteration)
        previous = list(state.get("local_evidence") or [])
        trace: List[Dict[str, Any]] = list(state.get("local_rag_trace") or [])
        stats = dict(state.get("retrieval_stats") or {})
        new_evidence: List[Dict[str, Any]] = []
        total_hits = 0

        filters = self._rag_filter_kwargs(state)

        def _fetch_local(item: Dict[str, Any]) -> tuple[str, List[Dict[str, Any]], Dict[str, Any]]:
            text = str(item.get("query") or "")
            try:
                records, search_stats = knowledge_base_search(
                    text, self.config, rag=self.rag, **filters
                )
                return text, records or [], search_stats or {}
            except Exception as exc:  # noqa: BLE001
                logger.warning("本地检索异常 query=%s：%s", text, exc)
                return text, [], {"ok": False, "hits": 0, "error": str(exc)}

        results = self._run_parallel(queries, _fetch_local)
        for q_index, (item, (text, records, search_stats)) in enumerate(
            zip(queries, results), start=1
        ):
            total_hits += int(search_stats.get("hits") or 0)
            trace.append({"query": text, "reason": item.get("reason", ""), **search_stats})
            if not records:
                continue
            raw_records = [
                {
                    "source_id": f"LOC{iteration + 1}_{q_index}-{r_index}",
                    "title": record.get("title", ""),
                    "doc_id": record.get("doc_id", ""),
                    "source": record.get("source", ""),
                    "domain": "",
                    "snippet": record.get("snippet", ""),
                    "source_type": "local",
                    "score": record.get("score", 0),
                    "metadata": record.get("metadata", {}),
                }
                for r_index, record in enumerate(records, start=1)
            ]
            new_evidence.extend(
                self._summarize_records(raw_records, "evidence", config, str(state.get("query") or ""))
            )

        merged = merge_unique([*previous, *new_evidence])
        stats.update(
            {
                "iteration": iteration,
                "local_queries": [str(item.get("query") or "") for item in queries],
                "local_hits": total_hits,
                "local_evidence": len(merged),
            }
        )
        self._emit(
            config,
            {
                "type": "sources",
                "channel": "local",
                "sources": [self._public_source(item) for item in new_evidence],
            },
        )
        return {
            "local_evidence": merged,
            "local_rag_trace": trace,
            "retrieval_stats": stats,
            "phase": "local_rag_done",
        }

    # ================================================================== 7. 证据融合
    def fuse(self, state: VolunteerState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
        """确定性融合两路证据：去重、排序、建立证据池与审计标记。

        不再调用 LLM；证据的「理解与交叉验证」下沉到 finalize，由模型结合 SQL
        结构化推荐统一完成，从而避免重复支付两次模型往返。
        """
        self._phase(config, "fuse", "正在融合证据…")
        web_evidence = list(state.get("web_evidence") or [])
        local_evidence = list(state.get("local_evidence") or [])
        all_evidence = merge_unique([*web_evidence, *local_evidence])
        source_index = [self._public_source(item) for item in all_evidence]

        if not all_evidence:
            return {
                "fusion": "两路检索均未取得可用证据。",
                "evidence_pool": [],
                "source_index": [],
                "audit_flags": [{"type": "信息缺口", "detail": "联网与本地知识库均未命中，建议先灌入语料或使用更具体的关键词。"}],
                "gaps": [],
                "phase": "fuse_done",
            }

        # 可靠性优先、相关度其次，只保留 top 证据，控制 finalize 的输入规模
        reliability_rank = {"高": 0, "中": 1, "低": 2}
        ranked = sorted(
            all_evidence,
            key=lambda item: (
                reliability_rank.get(str(item.get("reliability")), 2),
                -float(item.get("relevance") or 0.0),
            ),
        )
        top = ranked[:12]

        pool: List[Dict[str, Any]] = []
        for item in top:
            points = list(item.get("key_points") or [])
            claim = str(item.get("summary") or (points[0] if points else ""))[:300]
            support_level = "强" if item.get("reliability") == "高" else ("中" if item.get("reliability") == "中" else "弱")
            pool.append(
                {
                    "source_id": item.get("source_id", ""),
                    "source_type": item.get("source_type", ""),
                    "title": item.get("title", ""),
                    "domain": item.get("domain", "") or item.get("doc_id", ""),
                    "claim": claim,
                    "support_level": support_level,
                    "reliability": item.get("reliability", "未知"),
                    "note": f"{item.get('source_type', '')}｜可靠性 {item.get('reliability', '未知')}",
                }
            )

        audit_flags: List[Dict[str, Any]] = []
        low = [item["source_id"] for item in all_evidence if item.get("reliability") == "低"]
        if low:
            audit_flags.append(
                {"type": "来源可靠性", "detail": f"以下来源可靠性较低，结论需交叉验证：{'、'.join(low[:5])}"}
            )
        audit_flags.append(
            {"type": "时效风险", "detail": "分数与招生计划逐年变化，请以当年官方公布为准。"}
        )

        fusion = (
            f"本地知识库 {len(local_evidence)} 条、联网 {len(web_evidence)} 条，"
            f"合并去重后 {len(all_evidence)} 条证据，取前 {len(top)} 条参与回答。"
        )
        return {
            "fusion": fusion,
            "evidence_pool": pool,
            "source_index": source_index,
            "audit_flags": audit_flags,
            "gaps": [],  # 不在此制造信息缺口，避免触发无意义的补搜
            "phase": "fuse_done",
        }

    # ================================================================== 8. 推荐
    def recommend(self, state: VolunteerState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
        """生成冲/稳/保三档志愿建议。

        优先走「结构化投档线查询」（`scores.py`）：只要画像里有可计算的综合分，
        就用 SQL 精确分档（2026 主年，2024/2025 参考年不混算）；模型只负责润色理由。
        拿不到结构化数据时才回落到纯模型生成。
        """
        if str(state.get("response_mode") or "") != "recommend":
            logger.warning(
                "recommend 收到非推荐模式（%s），跳过生成", state.get("response_mode")
            )
            return {
                "recommendations": {"chong": [], "wen": [], "bao": []},
                "recommendation_summary": "",
                "recommendation_source": "",
                "eligibility": {},
                "needs_more": False,
                "phase": "recommend_skipped",
            }
        self._phase(config, "recommend", "正在生成志愿建议…")
        profile = state.get("profile") or {}
        pool = list(state.get("evidence_pool") or [])
        iteration = int(state.get("iteration") or 0)
        max_iterations = int(state.get("max_iterations") or self.config.max_iterations)

        recommendations: Dict[str, List[Dict[str, Any]]] = {"chong": [], "wen": [], "bao": []}
        summary = ""
        gaps: List[str] = list(state.get("gaps") or [])
        follow_ups: List[str] = []

        # --- 先用结构化数据分档（最可靠）---
        structured = self._structured_recommend(
            profile, evidence_pool=list(state.get("evidence_pool") or [])
        )
        if structured is not None:
            recommendations = structured["recommendations"]
            summary = structured["summary"]
            gaps = structured["gaps"]
            self._emit(
                config,
                {
                    "type": "recommendation",
                    "recommendations": recommendations,
                    "summary": summary,
                    "gaps": gaps,
                    "source": "structured",
                },
            )
            return {
                "recommendations": recommendations,
                "recommendation_summary": summary,
                "recommendation_source": "structured",
                "eligibility": structured.get("eligibility") or {},
                "analysis": summary,
                "gaps": gaps,
                "follow_up_questions": follow_ups or list(state.get("follow_up_questions") or []),
                "needs_more": False,  # 结构化数据已给出结果，无需再补搜
                "phase": "recommend_done",
            }

        if pool:
            payload, _raw = self._call(
                "recommend",
                f"考生画像：{json.dumps(profile, ensure_ascii=False)}\n\n"
                f"检索规划：{state.get('plan', '')}\n\n"
                f"证据融合结论：{state.get('fusion', '')}\n\n"
                f"证据池：\n{json.dumps(pool, ensure_ascii=False)}\n\n"
                f"已知信息缺口：{json.dumps(gaps, ensure_ascii=False)}\n\n"
                "请输出冲稳保建议 JSON。",
                temperature=0.3,
            )
            payload = payload or {}
            for key in ("chong", "wen", "bao"):
                for item in _as_list(payload.get(key)):
                    if not isinstance(item, dict):
                        continue
                    college = str(item.get("college") or "").strip()
                    major = str(item.get("major") or "").strip()
                    if not college and not major:
                        continue
                    recommendations[key].append(
                        {
                            "college": college or "（待定院校）",
                            "major": major or "（待定专业）",
                            "stage": str(item.get("stage") or "本科提前批"),
                            "refer_score": str(item.get("refer_score") or "以官方公布为准"),
                            "probability": str(item.get("probability") or ""),
                            "reason": str(item.get("reason") or "")[:400],
                            "risk": str(item.get("risk") or "")[:300],
                        }
                    )
            summary = str(payload.get("summary") or "")
            gaps = _clean_str_list(payload.get("gaps"), 5) or gaps
            follow_ups = _clean_str_list(payload.get("follow_up_questions"), 3)

        if not any(recommendations.values()):
            summary = summary or (
                "当前证据不足以给出具体的院校专业梯度。可以先补充：生源省份与科类、文化课与统考成绩（或位次）、"
                "意向专业与城市，我会重新检索并给出冲稳保建议。"
            )
            follow_ups = follow_ups or [
                "你的生源省份和艺术类科类是什么？",
                "文化课总分与省级统考成绩（或位次）分别是多少？",
                "有没有明确想学的专业或想去的城市？",
            ]
            gaps = gaps or ["缺少考生成绩与省份信息"]

        needs_more = (
            bool(self.config.enable_reflect)
            and bool(gaps)
            and iteration < max_iterations
            and bool(pool)
        )
        if follow_ups:
            self._emit(
                config,
                {
                    "type": "recommendation",
                    "recommendations": recommendations,
                    "summary": summary,
                    "gaps": gaps,
                    "follow_up_questions": follow_ups,
                },
            )
        else:
            self._emit(
                config,
                {"type": "recommendation", "recommendations": recommendations, "summary": summary, "gaps": gaps},
            )

        return {
            "recommendations": recommendations,
            "recommendation_summary": summary,
            "recommendation_source": "llm",
            "eligibility": {},
            "analysis": summary,
            "gaps": gaps,
            "follow_up_questions": follow_ups or list(state.get("follow_up_questions") or []),
            "needs_more": needs_more,
            "phase": "recommend_done",
        }

    def _structured_recommend(
        self,
        profile: Dict[str, Any],
        *,
        evidence_pool: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """基于结构化投档线数据给出冲稳保三档；没有可用分数时返回 None。

        在 SQL 分档基础上增加：
          * 意向专业优先/过滤：专业组名称直接命中优先；同科类作为兜底，
            卡片专业文案优先展示匹配到的意向专业；
          * 证据参与卡片：负面证据可移除卡片（每档至少保留 3 张），存疑证据只做标注；
          * 综合分位次写入摘要与推荐理由；统考位次由 profile 携带。
        只使用主年（`is_primary=1`），绝不把参考年混入分差计算。
        """
        combined = profile.get("comprehensive_score")
        if not combined:
            est = profile.get("comprehensive_estimate") or {}
            # ★ 拒绝使用 deprecated 的通用估算（百分制），它的量纲与投档线不一致
            if est.get("deprecated") or est.get("warning"):
                return None
            combined = est.get("comprehensive_score")
        if not combined:
            return None
        try:
            my_score = float(combined)
        except (TypeError, ValueError):
            return None

        province = str(profile.get("province") or "").strip() or None
        category = str(profile.get("category") or "").strip() or None
        if not category:
            return None  # 没有科类无法筛选

        # ★ 戏曲类不进入平行组（走省际联考、非平行组「院校+专业」），不做平行组推荐
        if "戏曲" in category:
            return {
                "recommendations": {"chong": [], "wen": [], "bao": []},
                "summary": "戏曲类专业走省际联考、安排在非平行组（院校+专业），不参与平行组投档，无法按平行组投档线给出冲稳保推荐。",
                "gaps": ["戏曲类不走平行组"],
                "source": "structured",
            }

        db = self.config.resolve_path(self.config.scores_db_path)

        # ★ 先做资格判断：文化/专业两条控制线都过才有资格填报本科提前批平行组
        culture_score = profile.get("culture_score")
        province_score = profile.get("province_score")
        eligibility = None
        if culture_score is not None and province_score is not None:
            try:
                from .scores import check_eligibility

                eligibility = check_eligibility(
                    float(culture_score), float(province_score),
                    category=category, db_path=db,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("资格判断失败（不影响后续推荐）：%s", exc)
        # 没过线 → 给出明确提示，不做冲稳保推荐
        if eligibility and eligibility.get("ok") and eligibility.get("eligible") is False:
            note = eligibility.get("message", "")
            return {
                "recommendations": {"chong": [], "wen": [], "bao": []},
                "summary": f"{note}。未过控制线，没有资格填报该批次，无法给出冲稳保推荐。",
                "gaps": ["未过录取控制分数线"],
                "source": "structured",
                "eligibility": eligibility,
            }

        # 拉宽候选池，便于意向专业/证据过滤后仍能保证每档至少 3 条
        result = query_admission_scores(
            my_score,
            category=category,
            province=province,
            batch="本科提前批",      # ★ 锁定批次：否则本科提前批与高职专科批的投档线会混在一起分档
            tolerance=40.0,
            include_reference=False,  # ★ 主年 only（来自数据标记，不写死年份）
            chong_limit=20, wen_limit=40, bao_limit=20,
            db_path=db,
        )
        if not result.get("ok"):
            return None
        primary_year = result.get("primary_year")

        preferred_raw = [str(m).strip() for m in (profile.get("preferred_majors") or []) if str(m).strip()]
        matched_preferred = majors_matching_category(preferred_raw, category)
        evidence_pool = list(evidence_pool or [])

        # 综合分位次（表缺失时为 None）
        my_rank: Optional[int] = None
        try:
            profile_rank = profile.get("comprehensive_rank")
            if profile_rank not in (None, "", 0):
                my_rank = int(profile_rank)
            else:
                rank_info = lookup_score_rank(
                    my_score,
                    exam_type="comprehensive",
                    year=primary_year,
                    province=province,
                    category=category,
                    db_path=db,
                )
                if rank_info:
                    my_rank = int(rank_info["rank"])
        except (TypeError, ValueError):
            my_rank = None

        rank_cache: Dict[float, Optional[Dict[str, Any]]] = {}

        def school_rank(score_value: Any) -> Optional[Dict[str, Any]]:
            try:
                key = float(score_value)
            except (TypeError, ValueError):
                return None
            if key not in rank_cache:
                rank_cache[key] = lookup_score_rank(
                    key,
                    exam_type="comprehensive",
                    year=primary_year,
                    province=province,
                    category=category,
                    db_path=db,
                )
            return rank_cache[key]

        candidates: Dict[str, List[Dict[str, Any]]] = {"chong": [], "wen": [], "bao": []}
        evidence_annotated = 0
        for key in ("chong", "wen", "bao"):
            for item in result["buckets"].get(key) or []:
                year = item.get("year", primary_year)
                try:
                    score_value = float(item.get("score", 0))
                except (TypeError, ValueError):
                    score_value = 0.0
                diff = score_value - my_score
                if abs(diff) < 1.0:
                    diff_text = "与你分数基本持平"
                else:
                    diff_text = f"与你相差 {diff:+.1f} 分"

                item_category = str(item.get("category") or category or "")
                group_text = " ".join(
                    str(item.get(k) or "")
                    for k in ("group_name", "category_full", "category")
                )
                direct_match = any(
                    pm in group_text or (pm.split("（")[0].split("(")[0].strip() in group_text)
                    for pm in preferred_raw
                )
                priority = 0 if direct_match else (1 if item_category == category else 2)

                major_text = major_display_for_category(preferred_raw, item_category)
                risk = "投档线为投档最低分，非录取最低分；所列专业为意向/类别举例，具体专业以该专业组招生计划为准"
                negative, conflict = _evidence_hits_for_school(
                    str(item.get("school") or ""), evidence_pool
                )
                drop = False
                if negative:
                    risk += f"；证据提示：{negative[:100]}"
                    drop = True
                    evidence_annotated += 1
                elif conflict:
                    risk += f"；证据提示（存疑）：{conflict[:100]}"
                    evidence_annotated += 1

                reason = f"{year} 年 {item_category} 投档线 {item.get('score')}，{diff_text}"
                rank_info = school_rank(score_value)
                if rank_info:
                    if my_rank:
                        reason += f"；综合分位次约 {rank_info['rank']}，你约 {my_rank}"
                    else:
                        reason += f"；综合分位次约 {rank_info['rank']}"

                candidates[key].append(
                    {
                        "priority": priority,
                        "drop": drop,
                        "item": {
                            "college": item.get("school", ""),
                            "major": major_text,
                            "stage": item.get("batch", "本科提前批"),
                            "refer_score": f"{item.get('score')}（{year} 投档线，专业组 {item.get('group_no')}）",
                            "probability": "",
                            "reason": reason,
                            "risk": risk,
                        },
                    }
                )

        target_limits = {"chong": 5, "wen": 10, "bao": 5}
        recs: Dict[str, List[Dict[str, Any]]] = {"chong": [], "wen": [], "bao": []}
        shortages: List[str] = []
        dropped_count = 0
        for key in ("chong", "wen", "bao"):
            rows = sorted(candidates[key], key=lambda candidate: candidate["priority"])
            clean = [candidate for candidate in rows if not candidate["drop"]]
            chosen = clean[: target_limits[key]]
            # 证据过滤后不足 3 条 → 把带风险提示的卡片补回来，保证每档至少 3 条
            if len(chosen) < 3:
                for candidate in rows:
                    if not candidate["drop"] or candidate in chosen:
                        continue
                    chosen.append(candidate)
                    if len(chosen) >= 3:
                        break
            if len(chosen) < 3:
                shortages.append(key)
            recs[key] = [candidate["item"] for candidate in chosen]
            dropped_count += sum(
                1 for candidate in rows if candidate["drop"] and candidate not in chosen
            )

        if not any(recs.values()):
            return None
        counts = {key: len(recs[key]) for key in ("chong", "wen", "bao")}
        total = sum(counts.values())
        scope = f"{province}{category}" if province else f"（全国）{category}"
        eligibility_note = ""
        if eligibility and eligibility.get("ok"):
            eligibility_note = (
                f"（控制线：文化 {eligibility['culture_line']} / 专业 {eligibility['major_line']}，已过线）"
            )
        rank_parts: List[str] = []
        if profile.get("province_rank") not in (None, "", 0):
            rank_parts.append(f"统考位次约 {profile.get('province_rank')}")
        if my_rank:
            rank_parts.append(f"综合分位次约 {my_rank}")
        rank_note = ("；" + "，".join(rank_parts)) if rank_parts else ""
        evidence_note = ""
        if evidence_pool:
            evidence_note = f"已结合 {len(evidence_pool)} 条证据校验"
            if dropped_count:
                evidence_note += f"，移除/替换风险项 {dropped_count} 条"
            if evidence_annotated:
                evidence_note += f"，标注 {evidence_annotated} 条"
        preference_note = ""
        if preferred_raw and not matched_preferred:
            preference_note = (
                f"；意向专业 {'、'.join(preferred_raw[:3])} 与当前科类不匹配，按科类展示"
            )
        shortage_labels = {"chong": "冲", "wen": "稳", "bao": "保"}
        shortage_note = ""
        gaps: List[str] = []
        if shortages:
            shortage_note = "；" + "、".join(shortage_labels[k] for k in shortages) + "档可用院校不足 3 条"
            gaps = [f"{shortage_labels[k]}档可用院校不足 3 条" for k in shortages]

        return {
            "recommendations": recs,
            "summary": (
                f"基于 {primary_year} 年投档线（仅主年，参考年未混入）按综合分 {my_score:.1f} 分分档{rank_note}；"
                f"{scope} 给出 冲{counts['chong']}/稳{counts['wen']}/保{counts['bao']} 共 {total} 个院校专业组。"
                f"{eligibility_note}{evidence_note}{preference_note}{shortage_note}"
            ),
            "gaps": gaps,
            "source": "structured",
            "eligibility": eligibility or {},
        }

    # ================================================================== 9. 反思补搜
    def reflect(self, state: VolunteerState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
        """根据信息缺口生成补充检索计划，并把迭代计数 +1。"""
        self._phase(config, "reflect", "正在补充检索…")
        gaps = list(state.get("gaps") or [])
        executed = [
            str(item.get("query"))
            for item in [*(state.get("search_plan") or []), *(state.get("supplementary_queries") or [])]
        ]
        payload, _raw = self._call(
            "reflect",
            f"信息缺口：{json.dumps(gaps, ensure_ascii=False)}\n"
            f"已执行过的检索词：{json.dumps(executed, ensure_ascii=False)}\n"
            f"考生画像：{json.dumps(state.get('profile') or {}, ensure_ascii=False)}\n\n"
            "请输出补充检索计划 JSON。",
            temperature=0.2,
        )
        payload = payload or {}
        queries: List[Dict[str, Any]] = []
        for item in _as_list(payload.get("queries")):
            if not isinstance(item, dict):
                continue
            channel = str(item.get("channel") or "web").lower()
            text = str(item.get("query") or "").strip()
            if channel not in {"web", "local"} or not text or text in executed:
                continue
            queries.append({"channel": channel, "query": text, "reason": str(item.get("reason") or "")[:80]})
        if not queries:
            profile = state.get("profile") or {}
            queries = [
                item
                for item in default_search_plan(profile, str(state.get("query") or ""))
                if str(item.get("query")) not in executed
            ][:2]
        return {
            "supplementary_queries": queries,
            "iteration": int(state.get("iteration") or 0) + 1,
            "needs_more": False,
            "phase": "reflect_done",
        }

    # ================================================================== 10. 撰写
    def finalize(self, state: VolunteerState, config: Optional[RunnableConfig] = None) -> Dict[str, Any]:
        """最终答复：推荐模式下基于 SQL 推荐 + 证据作答；咨询模式下只答政策/折算/规则。

        即使两路检索都没命中证据，也会按模式作答；模型不可用时回退到确定性的
        `_compose_answer`（推荐 / 咨询各有模板）。
        """
        mode = str(state.get("response_mode") or "consult")
        is_recommend = mode == "recommend"
        is_followup = mode == "followup"
        if is_recommend:
            task = "finalize"
            phase_message = "正在综合成绩与证据，生成建议…"
        elif is_followup:
            task = "finalize_followup"
            phase_message = "正在结合上一轮推荐回答追问…"
        else:
            task = "finalize_consult"
            phase_message = "正在整理政策与折算口径…"
        self._phase(config, "finalize", phase_message)
        answer = ""
        model = None
        stream_failed = False
        system_prompt = task_prompt(task)
        if is_recommend:
            user_prompt = self._finalize_user_prompt(state)
        elif is_followup:
            user_prompt = self._finalize_followup_prompt(state)
        else:
            user_prompt = self._finalize_consult_prompt(state)
        try:
            model = self._llm(task, 0.2)
            chunks: List[str] = []
            for delta in stream_text(model, system_prompt, user_prompt):
                if not delta:
                    continue
                chunks.append(delta)
                self._emit(config, {"type": "answer_delta", "delta": delta})
            answer = "".join(chunks).strip()
        except Exception as exc:  # noqa: BLE001
            stream_failed = True
            logger.warning("finalize 流式调用失败：%s", exc)
        if (stream_failed or not answer) and model is not None:
            # 流式失败或未产出文本：退回一次性调用（带重试），最后再退回模板
            try:
                answer = invoke_text(
                    model,
                    system_prompt,
                    user_prompt,
                    retries=self.config.llm_max_retries,
                ).strip()
            except Exception as exc:  # noqa: BLE001
                logger.warning("finalize 模型调用失败，回退到模板：%s", exc)
        answer = (answer or "").strip()
        if not answer:
            answer = self._compose_answer(state)
        # 双保险：即使模型把证据编号写进正文，也绝不向用户展示内部参考资料 ID
        answer = strip_citation_markers(answer).strip()
        result: Dict[str, Any] = {
            "answer": answer,
            "answer_markdown": answer,
            "draft": answer,
            "messages": [AIMessage(content=answer)],
            "response_mode": mode,
            "phase": "finalize_done",
        }
        if not is_recommend:
            # 双保险：非推荐模式无论上游写了什么，最终都不允许卡片流出
            result.update(
                {
                    "recommendations": {"chong": [], "wen": [], "bao": []},
                    "recommendation_summary": "",
                    "recommendation_source": "",
                }
            )
        return result

    def _finalize_user_prompt(self, state: VolunteerState) -> str:
        """拼给 finalize 模型的上下文：画像 + 资格 + SQL 推荐 + 整合证据。"""
        profile = state.get("profile") or {}
        eligibility = state.get("eligibility") or {}
        recommendations = state.get("recommendations") or {}
        summary = strip_citation_markers(str(state.get("recommendation_summary") or ""))
        evidence_pool = state.get("evidence_pool") or []
        audit_flags = state.get("audit_flags") or []
        fusion = strip_citation_markers(str(state.get("fusion") or ""))
        gaps = state.get("gaps") or []
        rank_info = {
            "province_rank": profile.get("province_rank"),
            "comprehensive_rank": profile.get("comprehensive_rank"),
        }
        return (
            f"考生问题：{state.get('query', '')}\n"
            f"考生画像：{json.dumps(profile, ensure_ascii=False)}\n"
            f"资格/控制线：{json.dumps(eligibility, ensure_ascii=False)}\n"
            f"位次信息：{json.dumps(rank_info, ensure_ascii=False)}\n\n"
            f"【结构化推荐（SQL 投档线）】\n{self._format_recommendations_for_prompt(recommendations) or '（无）'}\n"
            f"推荐摘要：{summary or '（无）'}\n\n"
            f"【RAG+Web 整合证据】\n{self._format_evidence_pool_for_prompt(evidence_pool) or '（无）'}\n"
            f"证据概览：{fusion or '（无）'}\n"
            f"审计提示：{strip_citation_markers(json.dumps(audit_flags, ensure_ascii=False))}\n"
            f"信息缺口：{json.dumps(gaps, ensure_ascii=False)}\n\n"
            "请输出最终答复（Markdown）。"
        )

    def _formula_context(self, state: VolunteerState) -> str:
        """政策咨询涉及综合分折算时，把已核实的官方口径直接交给模型/兜底文案。"""
        query = str(state.get("query") or "")
        formula_keywords = (
            "折算", "综合分", "公式", "占比", "各占", "比例", "怎么算", "如何算", "计算",
        )
        if not any(keyword in query for keyword in formula_keywords):
            return ""
        profile = state.get("profile") or {}
        province = str(profile.get("province") or "").strip()
        category = str(profile.get("category") or "").strip() or None
        if not province:
            return "未识别到省份；综合分折算口径按省份和科类不同，需要先确认省份（以及科类/年份）。"
        spec = get_province_formula(province, category)
        if not spec:
            return f"未配置 {province} 的综合分折算公式，请以该省当年艺术类招生工作实施办法为准。"
        return (
            f"{province} {category or '默认类别'}：{spec['label']}；"
            f"文化成绩权重 {spec['culture'] * 100:.0f}%、"
            f"专业统考权重 {spec['province'] * 100:.0f}%；"
            f"{spec['note']}；结果保留 {spec['decimals']} 位小数。"
        )

    def _finalize_consult_prompt(self, state: VolunteerState) -> str:
        """咨询模式的上下文：问题 + 画像 + 官方折算口径 + 整合证据。"""
        profile = state.get("profile") or {}
        evidence_pool = state.get("evidence_pool") or []
        fusion = strip_citation_markers(str(state.get("fusion") or ""))
        gaps = state.get("gaps") or []
        formula_context = self._formula_context(state)
        parts = [
            f"考生问题：{state.get('query', '')}",
            f"考生画像：{json.dumps(profile, ensure_ascii=False)}",
        ]
        if formula_context:
            parts.append(f"【综合分折算口径（系统已核实的配置）】\n{formula_context}")
        parts.extend(
            [
                f"【RAG+Web 整合证据】\n{self._format_evidence_pool_for_prompt(evidence_pool) or '（无）'}",
                f"证据概览：{fusion or '（无）'}",
                f"信息缺口：{json.dumps(gaps, ensure_ascii=False)}",
                "请直接回答用户问题（Markdown）。",
            ]
        )
        return "\n\n".join(parts)

    def _finalize_followup_prompt(self, state: VolunteerState) -> str:
        """追问模式的上下文：上一轮推荐卡片 + 当前问题 + 证据。"""
        profile = state.get("profile") or {}
        previous = state.get("previous_recommendations") or {}
        previous_text = (
            self._format_recommendations_for_prompt(previous)
            if isinstance(previous, dict)
            else "（无）"
        )
        evidence_pool = state.get("evidence_pool") or []
        fusion = strip_citation_markers(str(state.get("fusion") or ""))
        gaps = state.get("gaps") or []
        parts = [
            f"考生问题：{state.get('query', '')}",
            f"考生画像：{json.dumps(profile, ensure_ascii=False)}",
            f"【上一轮推荐卡片】\n{previous_text or '（无）'}",
            f"【RAG+Web 整合证据】\n{self._format_evidence_pool_for_prompt(evidence_pool) or '（无）'}",
            f"证据概览：{fusion or '（无）'}",
            f"信息缺口：{json.dumps(gaps, ensure_ascii=False)}",
            "请直接回答用户追问（Markdown）。",
        ]
        return "\n\n".join(parts)

    @staticmethod
    def _format_recommendations_for_prompt(recommendations: Dict[str, Any]) -> str:
        labels = {"chong": "冲", "wen": "稳", "bao": "保"}
        lines: List[str] = []
        for key in ("chong", "wen", "bao"):
            items = recommendations.get(key) or []
            if not items:
                lines.append(f"- {labels[key]}：无")
                continue
            for item in items:
                reason = f"｜理由：{item.get('reason')}" if item.get("reason") else ""
                risk = f"｜风险：{item.get('risk')}" if item.get("risk") else ""
                lines.append(
                    f"- {labels[key]}｜{item.get('college', '')}｜{item.get('major', '')}"
                    f"｜{item.get('refer_score', '')}{reason}{risk}"
                )
        return strip_citation_markers("\n".join(lines)) if lines else "（无）"

    @staticmethod
    def _format_evidence_pool_for_prompt(evidence_pool: Sequence[Dict[str, Any]]) -> str:
        lines: List[str] = []
        for item in evidence_pool:
            claim = strip_citation_markers(item.get("claim", ""))
            # 不把 source_id（WEB1_1-2 / LOC1_1-1）暴露给模型，避免模型照抄进正文
            lines.append(
                f"- （{item.get('support_level', '中')}/{item.get('reliability', '未知')}）{claim}"
            )
        return "\n".join(lines) if lines else "（无）"

    # ------------------------------------------------------------------ 内部实现
    def _run_parallel(self, items: Sequence[Any], worker: Callable[[Any], Any]) -> List[Any]:
        """按配置并发执行同一通道内的多个检索词；单条/串行配置时退化为顺序执行。"""
        if not items:
            return []
        workers = max(1, int(getattr(self.config, "search_max_workers", 3) or 3))
        if workers <= 1 or len(items) <= 1:
            return [worker(item) for item in items]
        with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
            return list(pool.map(worker, items))

    def _queries_for(self, state: VolunteerState, channel: str, iteration: int) -> List[Dict[str, Any]]:
        """取该通道要执行的检索词：迭代时用补充计划，首轮用主计划。"""
        if iteration > 0:
            supplementary = [
                item for item in (state.get("supplementary_queries") or []) if item.get("channel") == channel
            ]
            if supplementary:
                return supplementary[:3]
        plan = [item for item in (state.get("search_plan") or []) if item.get("channel") == channel]
        if plan:
            return plan[:3]
        fallback = [
            item
            for item in default_search_plan(state.get("profile") or {}, str(state.get("query") or ""))
            if item.get("channel") == channel
        ]
        return fallback[:3]

    def _summarize_records(
        self,
        raw_records: Sequence[Dict[str, Any]],
        task: str,
        config: Optional[RunnableConfig],
        query: str = "",
    ) -> List[Dict[str, Any]]:
        """把原始检索结果规则化成结构化证据（不再逐条调用 LLM）。

        设计变化：最终答复由 finalize 阶段统一交给模型，结合 SQL 推荐与这里的证据
        一起生成，因此这里只做轻量整理即可，避免 web/local 分支产生大量 LLM 往返。
        """
        if not raw_records:
            return []
        evidence: List[Dict[str, Any]] = []
        for record in raw_records:
            snippet = str(record.get("snippet") or "").strip()
            title = str(record.get("title") or "").strip()
            source_type = str(record.get("source_type") or "web")
            domain = str(record.get("domain") or record.get("doc_id") or "")
            try:
                relevance = float(record.get("score") or record.get("relevance") or 0.6)
            except (TypeError, ValueError):
                relevance = 0.6
            evidence.append(
                {
                    **record,
                    "key_points": self._key_points_from_snippet(snippet, title),
                    "reliability": _reliability_of(domain, source_type),
                    "relevance": max(0.0, min(1.0, relevance)),
                    "summary": (snippet or title)[:300],
                }
            )
        return evidence

    @staticmethod
    def _key_points_from_snippet(snippet: str, title: str) -> List[str]:
        """把摘要/标题按标点切成最多 3 条短要点（规则版，不依赖模型）。"""
        text = re.sub(r"\s+", " ", (snippet or title or "").strip())
        if not text:
            return []
        parts = [p.strip() for p in re.split(r"[。；;！？!?]", text) if p.strip()]
        if not parts:
            parts = [text]
        points: List[str] = []
        for part in parts:
            part = re.sub(r"\s+", " ", part)
            if len(part) > 60:
                part = part[:60] + "…"
            if part and part not in points:
                points.append(part)
            if len(points) >= 3:
                break
        return points

    @staticmethod
    def _public_source(item: Dict[str, Any]) -> Dict[str, Any]:
        """给前端/接口用的来源信息（不含内部字段）。"""
        return {
            "source_id": item.get("source_id", ""),
            "title": item.get("title", ""),
            "url": item.get("url", ""),
            "domain": item.get("domain", "") or item.get("doc_id", ""),
            "source_type": item.get("source_type", ""),
            "snippet": str(item.get("snippet") or "")[:300],
            "reliability": item.get("reliability", ""),
        }

    @staticmethod
    def _fmt_score(value: Any) -> str:
        if value in (None, ""):
            return "—"
        try:
            number = float(value)
        except (TypeError, ValueError):
            return str(value)
        if number.is_integer():
            return str(int(number))
        return f"{number:.1f}".rstrip("0").rstrip(".")

    @staticmethod
    def _bucket_ranges(recommendations: Dict[str, Any]) -> Dict[str, tuple]:
        """从每条建议的 refer_score 里提取投档线数值，返回各档 min/max。"""
        ranges: Dict[str, tuple] = {}
        for key in ("chong", "wen", "bao"):
            scores: List[float] = []
            for item in recommendations.get(key) or []:
                match = re.match(r"\s*(\d+(?:\.\d+)?)", str(item.get("refer_score") or ""))
                if match:
                    scores.append(float(match.group(1)))
            if scores:
                ranges[key] = (min(scores), max(scores))
        return ranges

    def _compose_consult_answer(self, state: VolunteerState) -> str:
        """咨询模式兜底：有官方折算口径就精确回答，否则用证据要点/提示补充。"""
        formula = self._formula_context(state)
        if formula:
            profile = state.get("profile") or {}
            estimate = profile.get("comprehensive_estimate") or {}
            comprehensive = profile.get("comprehensive_score")
            if comprehensive in (None, "") and estimate and not estimate.get("deprecated"):
                comprehensive = estimate.get("comprehensive_score")
            lines: List[str] = ["### 综合分折算", "", f"- {formula}", ""]
            if comprehensive not in (None, ""):
                lines.append(f"- 按你的分数，综合分约 **{self._fmt_score(comprehensive)} 分**。")
            else:
                lines.append("- 把你的文化课成绩和统考成绩发我，我可以直接按这个公式帮你算。")
            lines.extend(
                [
                    "",
                    "> 折算口径以生源省当年艺术类招生工作实施办法与官方公布为准。",
                ]
            )
            return "\n".join(lines).strip()

        evidence_pool = state.get("evidence_pool") or []
        lines = ["### 解答", ""]
        shown = 0
        for item in evidence_pool[:3]:
            claim = str(
                item.get("claim") or item.get("note") or item.get("summary") or ""
            ).strip()
            if claim:
                lines.append(f"- {claim[:240]}")
                shown += 1
        if not shown:
            lines.append("- 目前没有检索到足够明确的权威口径，请补充省份、科类、年份后再问。")
        lines.extend(
            [
                "",
                "> 政策与分数口径请以省级招生考试机构及院校当年公布的信息为准。",
            ]
        )
        return "\n".join(lines).strip()

    def _compose_followup_answer(self, state: VolunteerState) -> str:
        """追问模式兜底：引用上一轮推荐院校，不重新生成卡片。"""
        previous = state.get("previous_recommendations") or {}
        names: List[str] = []
        if isinstance(previous, dict):
            for key in ("chong", "wen", "bao"):
                for item in previous.get(key) or []:
                    name = str((item or {}).get("college") or "").strip()
                    if name and name not in names:
                        names.append(name)
        lines: List[str] = ["### 追问答复", ""]
        if names:
            lines.append(f"上一轮推荐包含：{'、'.join(names[:8])}。")
        lines.append(
            "目前没有检索到足够明确的权威信息来回答这条追问，建议直接查看对应院校的招生章程或招生计划。"
            "如果你希望我按新的条件重新生成一版推荐，直接说“重排推荐”。"
        )
        lines.extend(
            [
                "",
                "> 招生计划、学费与录取要求请以院校当年公布的招生章程为准。",
            ]
        )
        return "\n".join(lines).strip()

    def _compose_answer(self, state: VolunteerState) -> str:
        """拼给考生看的简短 Markdown：推荐 / 咨询 / 追问各有模板。"""
        mode = str(state.get("response_mode") or "consult")
        if mode == "followup":
            return self._compose_followup_answer(state)
        if mode != "recommend":
            return self._compose_consult_answer(state)
        profile = state.get("profile") or {}
        recommendations = state.get("recommendations") or {}
        summary = strip_citation_markers(str(state.get("recommendation_summary") or ""))
        eligibility = state.get("eligibility") or {}
        lines: List[str] = ["### 成绩分析", ""]

        estimate = profile.get("comprehensive_estimate") or {}
        comprehensive = profile.get("comprehensive_score")
        if comprehensive in (None, "") and estimate and not estimate.get("deprecated"):
            comprehensive = estimate.get("comprehensive_score")
        if comprehensive not in (None, ""):
            formula = str(estimate.get("formula") or estimate.get("label") or "")
            formula_text = f"（{formula}）" if formula else ""
            lines.append(f"- 综合分：**{self._fmt_score(comprehensive)} 分**{formula_text}")
        else:
            lines.append("- 综合分：暂无该省官方折算结果（可补充文化分与统考分）")

        culture = profile.get("culture_score")
        province_score = profile.get("province_score")
        if culture not in (None, "") or province_score not in (None, ""):
            lines.append(
                f"- 文化 / 统考：{self._fmt_score(culture)} / {self._fmt_score(province_score)}"
            )
        rank = profile.get("province_rank")
        if rank not in (None, "", 0):
            lines.append(f"- 统考位次：约 {rank} 名")
        comp_rank = profile.get("comprehensive_rank")
        if comp_rank not in (None, "", 0):
            lines.append(f"- 综合分位次：约 {comp_rank} 名")

        if eligibility.get("ok"):
            status = "已过线" if eligibility.get("eligible") else "未过线"
            lines.append(
                f"- 资格线：{eligibility.get('year')} 年 {eligibility.get('category')} "
                f"{eligibility.get('batch')} 文化 {self._fmt_score(eligibility.get('culture_line'))} / "
                f"专业 {self._fmt_score(eligibility.get('major_line'))}，**{status}**"
            )

        counts = {
            key: len(recommendations.get(key) or []) for key in ("chong", "wen", "bao")
        }
        total = sum(counts.values())
        lines.extend(["", "### 志愿建议", ""])
        if total:
            basis = ""
            year_match = re.search(r"(20\d{2})\s*年投档线", summary)
            if year_match and state.get("recommendation_source") == "structured":
                basis = f"基于 {year_match.group(1)} 年投档线（仅主年）分档，"
            lines.append(
                f"{basis}共 {total} 条：冲 {counts['chong']} / 稳 {counts['wen']} / 保 {counts['bao']}，"
                "已按三档展示在下方。"
            )
            ranges = self._bucket_ranges(recommendations)
            if ranges:
                labels = {"chong": "冲", "wen": "稳", "bao": "保"}
                parts: List[str] = []
                for key in ("chong", "wen", "bao"):
                    if key not in ranges:
                        continue
                    low, high = ranges[key]
                    span = (
                        f"{self._fmt_score(low)}–{self._fmt_score(high)} 分"
                        if high > low
                        else f"{self._fmt_score(low)} 分"
                    )
                    parts.append(f"{labels[key]} {span}")
                lines.append("参考投档线：" + "｜".join(parts) + "。")
            if state.get("recommendation_source") != "structured" and summary:
                lines.extend(["", summary])
        else:
            note = summary or (eligibility.get("message") if eligibility.get("ok") else "")
            lines.append(note or "暂无满足条件的冲稳保建议，请补充分数/位次或意向专业后重试。")

        lines.extend(
            [
                "",
                "> 分数、位次与投档线仅供参考，请以省级招生考试机构及院校招生章程公布的信息为准；本建议不构成录取承诺。",
            ]
        )
        return "\n".join(lines).strip()

__all__ = [
    "VolunteerNodes",
    "NODE_LABELS",
    "NODE_ORDER",
    "extract_json",
    "rule_intent",
    "rule_route_decision",
]
