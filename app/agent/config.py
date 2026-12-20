"""配置模块。

优先级：**环境变量 > config.json > 代码默认值**，空字符串视为未设置。
敏感项（API Key）只从环境变量 / config.json 读取，绝不写入日志或接口响应。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Optional

# 项目根目录：app/agent/config.py -> app/agent -> app -> <root>
ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = ROOT_DIR / "config.json"

# 在模块导入时把项目根 .env 载入进程环境变量，保证任何入口
# （uvicorn / CLI 灌库 / 自检脚本）都能读到同一份配置。
try:  # python-dotenv 缺失时退化为只读真实环境变量
    from dotenv import load_dotenv

    load_dotenv(ROOT_DIR / ".env", override=False)
except ImportError:  # pragma: no cover
    pass


def _env(name: str) -> Optional[str]:
    value = os.getenv(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    return text in {"1", "true", "yes", "on", "y"}


def _resolve_str(data: Dict[str, Any], key: str, env_key: str, default: str) -> str:
    env_value = _env(env_key)
    if env_value is not None:
        return env_value
    value = data.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    return default


def _resolve_int(data: Dict[str, Any], key: str, env_key: str, default: int) -> int:
    env_value = _env(env_key)
    raw: Any = env_value if env_value is not None else data.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _resolve_bool(data: Dict[str, Any], key: str, env_key: str, default: bool) -> bool:
    env_value = _env(env_key)
    raw: Any = env_value if env_value is not None else data.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    return _as_bool(raw)


def _resolve_float(data: Dict[str, Any], key: str, env_key: str, default: float) -> float:
    env_value = _env(env_key)
    raw: Any = env_value if env_value is not None else data.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class AppConfig:
    """运行期配置（不可变，会话级覆盖用 with_overrides）。"""

    # --- 模型 ---
    llm_provider: str = "tongyi"  # tongyi | openai | mock
    api_key: str = ""
    model: str = "qwen-plus"
    #: 辅助任务（intent / profile / plan / evidence / reflect）使用的小模型；留空则复用 model
    #: 本机实测 qwen-turbo 未开通，qwen-flash 可用且更快
    fast_model: str = "qwen-flash"
    embedding_model: str = "text-embedding-v1"
    #: 自定义 embedding 服务基址（OpenAI 兼容 /v1/embeddings），如内网私服
    #: http://192.168.1.10:11434/v1；留空则使用 DashScope 官方地址
    embedding_base_url: str = ""
    #: 自定义 embedding 服务密钥；留空则回退到 api_key
    embedding_api_key: str = ""
    #: embedding 请求超时（秒）；超时后主备都不可用则降级为关键词检索
    embedding_timeout: int = 10
    #: 备用 embedding 服务基址（主服务不可用时回退），留空则不启用备用
    embedding_fallback_base_url: str = ""
    #: 备用 embedding 服务密钥；留空则回退到 api_key
    embedding_fallback_api_key: str = ""
    #: 备用 embedding 模型名（如 text-embedding-v3），留空由 base_url 触发时默认 text-embedding-v3
    embedding_fallback_model: str = ""
    #: 备用模型输出维度（如 1024）；0 表示不显式指定、使用模型默认维度
    embedding_fallback_dimensions: int = 0
    summary_model: str = "qwen-plus"
    llm_base_url: str = ""
    llm_timeout: int = 60
    llm_max_retries: int = 1

    # --- 会话 ---
    tenant_id: str = "default_tenant"
    user_id: str = "default_user"
    thread_id: str = "default"
    max_iterations: int = 2
    #: 是否允许「推荐 → 补搜 → 再推荐」循环；默认关闭（绝大多数缺口补搜收益低）
    enable_reflect: bool = False

    # --- 记忆 ---
    enable_memory: bool = True
    short_term_ttl_seconds: int = 604800
    short_term_max_messages: int = 30
    short_term_summary_threshold: int = 20
    short_term_backend: str = "redis"  # redis | memory
    long_term_backend: str = "postgres"  # postgres | milvus | sqlite | disabled
    long_term_scope: str = "user"
    save_conversation_task: bool = False
    memory_top_k: int = 6

    # --- 存储后端 ---
    checkpointer_backend: str = "auto"  # auto | postgres | redis | memory
    enable_milvus: bool = True
    redis_url: str = ""
    postgres_dsn: str = ""
    milvus_host: str = ""
    milvus_port: int = 19530
    milvus_collection: str = "art_mentor_memory"

    # --- 本地知识库（RAG）---
    rag_collection: str = "art_mentor_knowledge"
    rag_chunk_size: int = 500
    rag_chunk_overlap: int = 50
    rag_top_k: int = 5
    rag_corpus_dir: str = "data/corpus"
    #: 检索模式：hybrid（向量+BM25，RRF 融合）| vector | keyword
    rag_retrieval_mode: str = "hybrid"
    #: 混合检索各路召回数量（向量 / BM25）
    rag_similarity_top_k: int = 15
    rag_sparse_top_k: int = 20
    #: RRF 融合参数
    rag_rrf_k: int = 60
    rag_vector_weight: float = 1.0
    rag_sparse_weight: float = 1.0
    #: 分数下限（0 表示不限；>0 时过滤低分片段）
    rag_score_cutoff: float = 0.0
    #: 可选重排：留空/ none 不启用；dashscope 用百炼 text-rerank
    rag_reranker_provider: str = ""
    rag_reranker_model: str = ""
    dashscope_rerank_url: str = (
        "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    )
    #: 向量库后端：local（SQLite+NumPy，默认）| qdrant（外部 Qdrant，不可达自动降级 local）
    rag_backend: str = "local"
    qdrant_url: str = ""
    qdrant_api_key: str = ""
    qdrant_timeout: int = 5

    # --- 联网搜索 ---
    web_search_provider: str = "bocha"  # bocha | offline
    web_search_count: int = 6
    #: 联网检索限定年份（0 表示不限）；用于博查 freshness 日期范围
    web_search_year: int = 2026
    bocha_api_key: str = ""
    #: 检索结果进程内缓存 TTL（秒）；<=0 关闭缓存
    search_cache_ttl: int = 1800
    #: 单通道内多个检索词并发执行的最大线程数（1 表示串行）
    search_max_workers: int = 3

    # --- 本地降级存储 ---
    sqlite_path: str = "data/art_mentor.db"
    local_vector_dir: str = "data/rag_local"
    #: 结构化投档线数据库（湖南 2024/2025/2026），供查询工具使用；空字符串表示禁用
    scores_db_path: str = "data/hunan_scores.sqlite"

    # --- 来源（不参与 to_dict 的密钥字段）---
    _config_path: Optional[str] = field(default=None, repr=False, compare=False)

    # ---------------------------------------------------------------- 构造
    @classmethod
    def from_file(cls, path: Optional[str | Path] = None) -> "AppConfig":
        config_path = Path(path) if path else DEFAULT_CONFIG_PATH
        data: Dict[str, Any] = {}
        if config_path.exists():
            try:
                data = json.loads(config_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:  # pragma: no cover
                raise ValueError(f"读取配置文件失败 {config_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"配置文件格式错误（应为 JSON 对象）: {config_path}")

        return cls(
            llm_provider=_resolve_str(data, "llm_provider", "LLM_PROVIDER", "tongyi").lower(),
            api_key=_resolve_str(data, "api_key", "DASHSCOPE_API_KEY", ""),
            model=_resolve_str(data, "model", "MODEL", "qwen-plus"),
            fast_model=_resolve_str(data, "fast_model", "FAST_MODEL", "qwen-flash"),
            embedding_model=_resolve_str(
                data, "embedding_model", "EMBEDDING_MODEL", "text-embedding-v1"
            ),
            embedding_base_url=_resolve_str(
                data, "embedding_base_url", "EMBEDDING_BASE_URL", ""
            ),
            embedding_api_key=_resolve_str(
                data, "embedding_api_key", "EMBEDDING_API_KEY", ""
            ),
            embedding_timeout=_resolve_int(
                data, "embedding_timeout", "EMBEDDING_TIMEOUT", 10
            ),
            embedding_fallback_base_url=_resolve_str(
                data, "embedding_fallback_base_url", "EMBEDDING_FALLBACK_BASE_URL", ""
            ),
            embedding_fallback_api_key=_resolve_str(
                data, "embedding_fallback_api_key", "EMBEDDING_FALLBACK_API_KEY", ""
            ),
            embedding_fallback_model=_resolve_str(
                data, "embedding_fallback_model", "EMBEDDING_FALLBACK_MODEL", ""
            ),
            embedding_fallback_dimensions=_resolve_int(
                data, "embedding_fallback_dimensions", "EMBEDDING_FALLBACK_DIMENSIONS", 0
            ),
            summary_model=_resolve_str(data, "summary_model", "SUMMARY_MODEL", "qwen-plus"),
            llm_base_url=_resolve_str(data, "llm_base_url", "LLM_BASE_URL", ""),
            llm_timeout=_resolve_int(data, "llm_timeout", "LLM_TIMEOUT", 60),
            llm_max_retries=_resolve_int(data, "llm_max_retries", "LLM_MAX_RETRIES", 1),
            tenant_id=_resolve_str(data, "tenant_id", "TENANT_ID", "default_tenant"),
            user_id=_resolve_str(data, "user_id", "USER_ID", "default_user"),
            thread_id=_resolve_str(data, "thread_id", "THREAD_ID", "default"),
            max_iterations=max(0, min(_resolve_int(data, "max_iterations", "MAX_ITERATIONS", 2), 5)),
            enable_reflect=_resolve_bool(data, "enable_reflect", "ENABLE_REFLECT", False),
            enable_memory=_resolve_bool(data, "enable_memory", "ENABLE_MEMORY", True),
            short_term_ttl_seconds=_resolve_int(
                data, "short_term_ttl_seconds", "SHORT_TERM_TTL_SECONDS", 604800
            ),
            short_term_max_messages=_resolve_int(
                data, "short_term_max_messages", "SHORT_TERM_MAX_MESSAGES", 30
            ),
            short_term_summary_threshold=_resolve_int(
                data, "short_term_summary_threshold", "SHORT_TERM_SUMMARY_THRESHOLD", 20
            ),
            short_term_backend=_resolve_str(
                data, "short_term_backend", "SHORT_TERM_BACKEND", "redis"
            ).lower(),
            long_term_backend=_resolve_str(
                data, "long_term_backend", "LONG_TERM_BACKEND", "postgres"
            ).lower(),
            long_term_scope=_resolve_str(data, "long_term_scope", "LONG_TERM_SCOPE", "user").lower(),
            save_conversation_task=_resolve_bool(
                data, "save_conversation_task", "SAVE_CONVERSATION_TASK", False
            ),
            memory_top_k=_resolve_int(data, "memory_top_k", "MEMORY_TOP_K", 6),
            checkpointer_backend=_resolve_str(
                data, "checkpointer_backend", "CHECKPOINTER_BACKEND", "auto"
            ).lower(),
            enable_milvus=_resolve_bool(data, "enable_milvus", "ENABLE_MILVUS", True),
            redis_url=_resolve_str(data, "redis_url", "REDIS_URL", ""),
            postgres_dsn=_resolve_str(data, "postgres_dsn", "POSTGRES_DSN", ""),
            milvus_host=_resolve_str(data, "milvus_host", "MILVUS_HOST", ""),
            milvus_port=_resolve_int(data, "milvus_port", "MILVUS_PORT", 19530),
            milvus_collection=_resolve_str(
                data, "milvus_collection", "MILVUS_COLLECTION", "art_mentor_memory"
            ),
            rag_collection=_resolve_str(
                data, "rag_collection", "RAG_COLLECTION", "art_mentor_knowledge"
            ),
            rag_chunk_size=_resolve_int(data, "rag_chunk_size", "RAG_CHUNK_SIZE", 500),
            rag_chunk_overlap=_resolve_int(data, "rag_chunk_overlap", "RAG_CHUNK_OVERLAP", 50),
            rag_top_k=_resolve_int(data, "rag_top_k", "RAG_TOP_K", 5),
            rag_corpus_dir=_resolve_str(data, "rag_corpus_dir", "RAG_CORPUS_DIR", "data/corpus"),
            rag_retrieval_mode=_resolve_str(
                data, "rag_retrieval_mode", "RAG_RETRIEVAL_MODE", "hybrid"
            ).lower(),
            rag_similarity_top_k=_resolve_int(
                data, "rag_similarity_top_k", "RAG_SIMILARITY_TOP_K", 15
            ),
            rag_sparse_top_k=_resolve_int(data, "rag_sparse_top_k", "RAG_SPARSE_TOP_K", 20),
            rag_rrf_k=_resolve_int(data, "rag_rrf_k", "RAG_RRF_K", 60),
            rag_vector_weight=_resolve_float(
                data, "rag_vector_weight", "RAG_VECTOR_WEIGHT", 1.0
            ),
            rag_sparse_weight=_resolve_float(
                data, "rag_sparse_weight", "RAG_SPARSE_WEIGHT", 1.0
            ),
            rag_score_cutoff=_resolve_float(
                data, "rag_score_cutoff", "RAG_SCORE_CUTOFF", 0.0
            ),
            rag_reranker_provider=_resolve_str(
                data, "rag_reranker_provider", "RAG_RERANKER", ""
            ).lower(),
            rag_reranker_model=_resolve_str(
                data, "rag_reranker_model", "RAG_RERANKER_MODEL", ""
            ),
            dashscope_rerank_url=_resolve_str(
                data,
                "dashscope_rerank_url",
                "DASHSCOPE_RERANK_URL",
                "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
            ),
            rag_backend=_resolve_str(data, "rag_backend", "RAG_BACKEND", "local").lower(),
            qdrant_url=_resolve_str(data, "qdrant_url", "QDRANT_URL", ""),
            qdrant_api_key=_resolve_str(data, "qdrant_api_key", "QDRANT_API_KEY", ""),
            qdrant_timeout=_resolve_int(data, "qdrant_timeout", "QDRANT_TIMEOUT", 5),
            web_search_provider=_resolve_str(
                data, "web_search_provider", "WEB_SEARCH_PROVIDER", "bocha"
            ).lower(),
            web_search_count=_resolve_int(data, "web_search_count", "WEB_SEARCH_COUNT", 6),
            web_search_year=max(0, _resolve_int(data, "web_search_year", "WEB_SEARCH_YEAR", 2026)),
            search_cache_ttl=_resolve_int(data, "search_cache_ttl", "SEARCH_CACHE_TTL", 1800),
            search_max_workers=max(
                1, min(_resolve_int(data, "search_max_workers", "SEARCH_MAX_WORKERS", 3), 8)
            ),
            bocha_api_key=_resolve_str(data, "bocha_api_key", "BOCHA_API_KEY", ""),
            sqlite_path=_resolve_str(data, "sqlite_path", "SQLITE_PATH", "data/art_mentor.db"),
            local_vector_dir=_resolve_str(
                data, "local_vector_dir", "LOCAL_VECTOR_DIR", "data/rag_local"
            ),
            scores_db_path=_resolve_str(
                data, "scores_db_path", "SCORES_DB_PATH", "data/hunan_scores.sqlite"
            ),
            _config_path=str(config_path),
        )

    def with_overrides(self, **kwargs: Any) -> "AppConfig":
        """返回覆盖部分字段后的新配置；None / 空值不覆盖。"""
        clean = {k: v for k, v in kwargs.items() if v is not None and v != ""}
        unknown = set(clean) - {f.name for f in self.__dataclass_fields__.values()}
        if unknown:
            raise ValueError(f"不支持的配置字段: {sorted(unknown)}")
        return replace(self, **clean)

    # ---------------------------------------------------------------- 路径
    def resolve_path(self, value: str | Path) -> Path:
        path = Path(value)
        return path if path.is_absolute() else (ROOT_DIR / path)

    @property
    def corpus_dir(self) -> Path:
        return self.resolve_path(self.rag_corpus_dir)

    @property
    def sqlite_file(self) -> Path:
        return self.resolve_path(self.sqlite_path)

    @property
    def vector_dir(self) -> Path:
        return self.resolve_path(self.local_vector_dir)

    @property
    def scores_db_file(self) -> Optional[Path]:
        """结构化投档线数据库路径；未配置时返回 None。"""
        if not self.scores_db_path:
            return None
        return self.resolve_path(self.scores_db_path)

    # ---------------------------------------------------------------- 视图
    @property
    def has_llm_key(self) -> bool:
        return bool(self.api_key) or self.llm_provider == "mock"

    def dependency_hint(self) -> Dict[str, Any]:
        """给 /health 用的「配置意图 vs 实际可用」摘要（不含任何密钥）。"""
        return {
            "llm_provider": self.llm_provider,
            "model": self.model,
            "llm_key_configured": bool(self.api_key),
            "web_search_provider": self.web_search_provider,
            "web_search_key_configured": bool(self.bocha_api_key),
            "redis_configured": bool(self.redis_url),
            "postgres_configured": bool(self.postgres_dsn),
            "milvus_configured": bool(self.milvus_host),
            "enable_milvus": self.enable_milvus,
        }


_CONFIG_CACHE: Dict[str, AppConfig] = {}


def get_config(path: Optional[str | Path] = None, *, refresh: bool = False) -> AppConfig:
    """带缓存的配置读取（供 service 层使用）。"""
    key = str(path or DEFAULT_CONFIG_PATH)
    if refresh or key not in _CONFIG_CACHE:
        _CONFIG_CACHE[key] = AppConfig.from_file(path)
    return _CONFIG_CACHE[key]
