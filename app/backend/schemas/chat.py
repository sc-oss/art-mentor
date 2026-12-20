"""HTTP 请求/响应模型。字段与前端 `src/types.ts` 一一对应。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator


# --------------------------------------------------------------------------- #
# 考生画像
# --------------------------------------------------------------------------- #
class ProfilePayload(BaseModel):
    """考生画像（前端可只传已知字段）。"""

    model_config = {"extra": "allow"}

    province: Optional[str] = Field(default=None, description="生源省份")
    category: Optional[str] = Field(default=None, description="艺术类科类")
    culture_score: Optional[float] = Field(default=None, ge=0, le=750)
    province_score: Optional[float] = Field(default=None, ge=0, le=1000)
    province_rank: Optional[int] = Field(default=None, ge=1)
    comprehensive_score: Optional[float] = Field(default=None, ge=0)
    school_exam: Optional[str] = None
    preferred_majors: List[str] = Field(default_factory=list)
    preferred_cities: List[str] = Field(default_factory=list)
    preferred_colleges: List[str] = Field(default_factory=list)
    priority: Optional[str] = None
    tuition_budget: Optional[str] = None
    constraints: List[str] = Field(default_factory=list)
    grade: Optional[str] = None


# --------------------------------------------------------------------------- #
# 对话
# --------------------------------------------------------------------------- #
class ChatRequest(BaseModel):
    """一次对话请求（`/chat/stream` 与 `/chat/run` 共用）。"""

    query: str = Field(min_length=1, max_length=2000, description="用户输入（文字或语音转写文本）")
    user_id: str = Field(default="default_user", min_length=1, max_length=64)
    thread_id: str = Field(default="default", min_length=1, max_length=64)
    tenant_id: str = Field(default="default_tenant", min_length=1, max_length=64)
    profile: Optional[ProfilePayload] = Field(default=None, description="前端已知的考生画像")
    max_iterations: Optional[int] = Field(default=None, ge=1, le=5)

    @field_validator("query")
    @classmethod
    def _strip_query(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("query 不能为空")
        return stripped


class RecommendationItem(BaseModel):
    college: str = ""
    major: str = ""
    stage: str = ""
    refer_score: str = ""
    probability: str = ""
    reason: str = ""
    risk: str = ""


class Recommendations(BaseModel):
    chong: List[RecommendationItem] = Field(default_factory=list)
    wen: List[RecommendationItem] = Field(default_factory=list)
    bao: List[RecommendationItem] = Field(default_factory=list)


class SourceItem(BaseModel):
    source_id: str = ""
    title: str = ""
    url: str = ""
    domain: str = ""
    source_type: str = ""
    snippet: str = ""
    reliability: str = ""


class ChatResponse(BaseModel):
    query: str = ""
    thread_id: str = ""
    user_id: str = ""
    route: str = ""
    response_mode: str = ""
    intent_category: str = ""
    answer: str = ""
    profile: Dict[str, Any] = Field(default_factory=dict)
    profile_missing: List[str] = Field(default_factory=list)
    follow_up_questions: List[str] = Field(default_factory=list)
    recommendations: Recommendations = Field(default_factory=Recommendations)
    recommendation_summary: str = ""
    sources: List[SourceItem] = Field(default_factory=list)
    audit_flags: List[Dict[str, Any]] = Field(default_factory=list)
    stats: Dict[str, Any] = Field(default_factory=dict)
    iteration: int = 0
    error: str = ""
    cancelled: bool = False


class HistoryMessage(BaseModel):
    role: str
    content: str
    created_at: str = ""
    #: 助手消息的推荐卡片（回放用；旧版本历史消息没有该字段）
    recommendations: Dict[str, Any] = Field(default_factory=dict)
    summary: str = ""
    #: 该轮的路由模式（recommend / consult / followup / clarify / chitchat）
    response_mode: str = ""


class HistoryResponse(BaseModel):
    thread_id: str
    user_id: str
    summary: str = ""
    messages: List[HistoryMessage] = Field(default_factory=list)
    profile: Dict[str, Any] = Field(default_factory=dict)


class ResetRequest(BaseModel):
    thread_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(default="default_user", min_length=1, max_length=64)
    tenant_id: str = Field(default="default_tenant", min_length=1, max_length=64)


class ResetResponse(BaseModel):
    thread_id: str
    cleared: bool


class ProfileResponse(BaseModel):
    user_id: str
    profile: Dict[str, Any] = Field(default_factory=dict)


# --------------------------------------------------------------------------- #
# 健康检查
# --------------------------------------------------------------------------- #
class HealthResponse(BaseModel):
    status: str = "ok"
    service: str = "art-mentor-backend"
    version: str = "0.1.0"
    initialized: bool = False
    dependencies: Dict[str, Any] = Field(default_factory=dict)


# --------------------------------------------------------------------------- #
# 知识库
# --------------------------------------------------------------------------- #
class KnowledgeStatsResponse(BaseModel):
    backend: str = "local"
    engine: str = ""
    retrieval_mode: str = ""
    vector_store: str = ""
    collection: str = ""
    documents: int = 0
    chunks: int = 0
    vectorized: int = 0
    qdrant_points: int = 0
    embedding_model: str = ""
    store_embedding_model: str = ""
    embedding_fallback_base_url: str = ""
    dim: int = 0
    embedding_ok: bool = False
    available: bool = True
    last_error: str = ""


class KnowledgeSearchResult(BaseModel):
    source_id: str = ""
    doc_id: str = ""
    title: str = ""
    snippet: str = ""
    score: float = 0.0
    metadata: Dict[str, Any] = Field(default_factory=dict)


class KnowledgeSearchResponse(BaseModel):
    query: str
    results: List[KnowledgeSearchResult] = Field(default_factory=list)


class IngestRequest(BaseModel):
    paths: Optional[List[str]] = Field(default=None, description="要灌入的文件/目录，缺省用 config.rag_corpus_dir")
    rebuild: bool = Field(default=False, description="灌入前是否清空现有分块")


class IngestResponse(BaseModel):
    files: int = 0
    documents: int = 0
    chunks: int = 0
    rebuild: bool = False
    skipped: List[str] = Field(default_factory=list)
    error: str = ""


class KnowledgeJobResponse(BaseModel):
    """上传灌库任务状态（前端轮询）。"""

    job_id: str
    status: str = "queued"  # queued | running | done | failed
    stage: str = ""
    progress: int = 0
    message: str = ""
    doc_id: str = ""
    file_name: str = ""
    title: str = ""
    chunks: int = 0
    error: str = ""
    warning: str = ""
    created_at: str = ""
    started_at: str = ""
    finished_at: str = ""
    metadata: Dict[str, Any] = Field(default_factory=dict)


class KnowledgeDocumentItem(BaseModel):
    doc_id: str
    title: str = ""
    source: str = ""
    chunks: int = 0
    vectorized: int = 0
    created_at: str = ""
    metadata: Dict[str, Any] = Field(default_factory=dict)


class KnowledgeDocumentsResponse(BaseModel):
    documents: List[KnowledgeDocumentItem] = Field(default_factory=list)
    total: int = 0


class KnowledgeDeleteResponse(BaseModel):
    found: bool = True
    doc_id: str = ""
    title: str = ""
    source: str = ""
    chunks: int = 0
    qdrant_deleted: bool = False
    files_deleted: List[str] = Field(default_factory=list)
    error: str = ""


# --------------------------------------------------------------------------- #
# 元数据
# --------------------------------------------------------------------------- #
class MetaOptionsResponse(BaseModel):
    provinces: List[str] = Field(default_factory=list)
    exam_categories: List[str] = Field(default_factory=list)
    stages: List[str] = Field(default_factory=list)
    priorities: List[str] = Field(default_factory=list)
    starter_prompts: List[str] = Field(default_factory=list)
    version: str = "0.1.0"


__all__ = [
    "ProfilePayload",
    "ChatRequest",
    "ChatResponse",
    "RecommendationItem",
    "Recommendations",
    "SourceItem",
    "HistoryMessage",
    "HistoryResponse",
    "ResetRequest",
    "ResetResponse",
    "ProfileResponse",
    "HealthResponse",
    "KnowledgeStatsResponse",
    "KnowledgeSearchResponse",
    "KnowledgeSearchResult",
    "IngestRequest",
    "IngestResponse",
    "KnowledgeJobResponse",
    "KnowledgeDocumentItem",
    "KnowledgeDocumentsResponse",
    "KnowledgeDeleteResponse",
    "MetaOptionsResponse",
]
