"""RAG 系统：基于 LlamaIndex 的本地知识库检索与灌库。

检索链路（融合 company_rag 的做法）：
    句子切分（LlamaIndex SentenceSplitter）
      → 向量检索（Qdrant 或 LocalVectorStore 余弦相似度，走主备 embedding 链路）
      ∥ BM25 关键词检索（jieba 倒排索引）
      → 加权 RRF 融合（LlamaIndex HybridRetriever）
      → 元数据过滤（year/province/category，宽松语义）
      → 可选 DashScope Rerank
      → 返回统一记录

向量库后端可选：
  * local  ：默认，SQLite + NumPy（chunks 文本 + 向量），零外部依赖；
  * qdrant ：`RAG_BACKEND=qdrant` + `QDRANT_URL`，启动时探测，不可达自动降级 local。
无论哪种后端，chunks 文本始终写入本地 SQLite（BM25 / 关键词兜底 / 元数据过滤都依赖它）。

Embedding 主流程不变：主 bge-m3（本地 Ollama）→ 备 DashScope v3（1024）→ 关键词兜底。
向量化不可用时自动切换为纯 BM25 关键词检索，不抛异常打断主流程。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
import warnings
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

import httpx
from llama_index.core.node_parser import SentenceSplitter
from llama_index.core.schema import NodeWithScore, QueryBundle

from ..config import AppConfig
from .embeddings import (
    EmbeddingClient,
    EmbeddingUnavailable,
    FallbackEmbeddingClient,
    normalize_embedding_url,
)
from .llama_components import (
    BM25Index,
    BM25Retriever,
    HybridRetriever,
    PlatformEmbedding,
    QdrantVectorRetriever,
    VectorRetriever,
)
from .local_store import LocalVectorStore

logger = logging.getLogger("art_mentor.rag")

DEFAULT_SEPARATORS = ["\n\n", "\n", "。", "！", "？", "；", "，", " ", ""]
DASHSCOPE_RERANK_URL = (
    "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
)


def split_text(text: str, chunk_size: int = 500, chunk_overlap: int = 50) -> List[str]:
    """切分文本：优先 LlamaIndex `SentenceSplitter`，失败时退化为段落切分。"""
    text = (text or "").strip()
    if not text:
        return []
    try:
        splitter = SentenceSplitter(chunk_size=chunk_size, chunk_overlap=chunk_overlap)
        return [chunk for chunk in splitter.split_text(text) if chunk.strip()]
    except Exception as exc:  # noqa: BLE001
        logger.warning("SentenceSplitter 切分失败，回退段落切分：%s", exc)
    chunks: List[str] = []
    buffer = ""
    for paragraph in text.split("\n\n"):
        if len(buffer) + len(paragraph) + 2 <= chunk_size:
            buffer = f"{buffer}\n\n{paragraph}" if buffer else paragraph
        else:
            if buffer:
                chunks.append(buffer)
            while len(paragraph) > chunk_size:
                chunks.append(paragraph[:chunk_size])
                paragraph = paragraph[chunk_size - chunk_overlap :]
            buffer = paragraph
    if buffer:
        chunks.append(buffer)
    return [chunk for chunk in chunks if chunk.strip()]


def parse_front_matter(raw: str) -> tuple[Dict[str, Any], str]:
    """解析 Markdown 头部的 YAML front-matter（只支持 key: value 与逗号列表）。"""
    if not raw.startswith("---"):
        return {}, raw
    lines = raw.splitlines()
    end_index = None
    for index in range(1, len(lines)):
        if lines[index].strip() in {"---", "..."}:
            end_index = index
            break
    if end_index is None:
        return {}, raw
    metadata: Dict[str, Any] = {}
    for line in lines[1:end_index]:
        if not line.strip() or line.strip().startswith("#"):
            continue
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if not key:
            continue
        if key in {"tags", "keywords", "aliases"} and "," in value and not value.startswith("["):
            metadata[key] = [item.strip() for item in value.split(",") if item.strip()]
        else:
            metadata[key] = value
    return metadata, "\n".join(lines[end_index + 1 :]).lstrip("\n")


class RAGSystem:
    """本地知识库门面（LlamaIndex 检索引擎 + 本地 SQLite 存储）。"""

    def __init__(self, config: AppConfig, *, force_backend: Optional[str] = None) -> None:
        self.config = config
        # 主 embedding 服务可指向内网私服（OpenAI 兼容 /v1/embeddings）；留空则走 DashScope
        primary = EmbeddingClient(
            api_key=config.embedding_api_key or config.api_key,
            model=config.embedding_model,
            timeout=config.embedding_timeout or config.llm_timeout,
            base_url=normalize_embedding_url(config.embedding_base_url),
        )
        fallback: Optional[EmbeddingClient] = None
        if config.embedding_fallback_base_url or config.embedding_fallback_model:
            fallback = EmbeddingClient(
                api_key=config.embedding_fallback_api_key or config.api_key,
                model=config.embedding_fallback_model or "text-embedding-v3",
                timeout=config.embedding_timeout or config.llm_timeout,
                base_url=normalize_embedding_url(config.embedding_fallback_base_url),
                dimensions=config.embedding_fallback_dimensions or None,
            )
        self.embeddings: Any = (
            FallbackEmbeddingClient(primary, fallback) if fallback is not None else primary
        )
        # LlamaIndex BaseEmbedding 适配（向量检索用）
        self.embed_model = PlatformEmbedding(self.embeddings, model_name=config.embedding_model)
        self._lock = threading.Lock()
        self._embedding_ok: Optional[bool] = None
        self._embedding_checked_at: float = 0.0
        self._last_error: str = ""
        self._model_mismatch_warned = False
        self.backend = "local"
        self._local = LocalVectorStore(config.vector_dir / "rag.sqlite3")
        self._retrieval_mode = str(getattr(config, "rag_retrieval_mode", "hybrid") or "hybrid").lower()
        self._bm25_lock = threading.Lock()
        self._bm25_version = -1
        self._bm25_index: Optional[BM25Index] = None
        # 可选 Qdrant 后端：连接失败时保持 local（不中断启动）
        self._qdrant_client: Any = None
        self._qdrant_store: Any = None
        self._qdrant_index: Any = None
        requested_backend = str(getattr(config, "rag_backend", "local") or "local").lower()
        if requested_backend == "qdrant":
            self._init_qdrant()
        if force_backend and str(force_backend).lower() == "milvus":
            logger.warning("RAG 已切换为 LlamaIndex 本地引擎，忽略 milvus 后端请求")
        logger.info(
            "RAG 引擎=LlamaIndex 模式=%s 存储=%s 向量模型=%s",
            self._retrieval_mode,
            self.backend,
            config.embedding_model,
        )

    # ------------------------------------------------------------------ Qdrant
    def _init_qdrant(self) -> None:
        """尝试连接 Qdrant；失败则保持 local 后端（不中断启动）。"""
        url = str(getattr(self.config, "qdrant_url", "") or "").strip()
        if not url:
            logger.warning("RAG_BACKEND=qdrant 但未配置 QDRANT_URL，降级为本地向量库")
            return
        try:
            from llama_index.core import VectorStoreIndex
            from llama_index.vector_stores.qdrant import QdrantVectorStore
            from qdrant_client import QdrantClient
        except ImportError as exc:
            logger.warning("Qdrant 依赖未安装（%s），降级为本地向量库", exc)
            return
        try:
            with warnings.catch_warnings():
                # 内网/SSH 隧道场景常用 http + api_key，qdrant-client 会告警但可正常工作
                warnings.filterwarnings(
                    "ignore", message="Api key is used with an insecure connection.*"
                )
                client = QdrantClient(
                    url=url,
                    api_key=str(getattr(self.config, "qdrant_api_key", "") or "") or None,
                    timeout=int(getattr(self.config, "qdrant_timeout", 5) or 5),
                )
            client.get_collections()  # 连通性校验
            vector_store = QdrantVectorStore(
                client=client,
                collection_name=self.config.rag_collection,
            )
            index = VectorStoreIndex.from_vector_store(vector_store, embed_model=self.embed_model)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Qdrant 不可用（%s），RAG 降级为本地向量库：%s", url, exc)
            return
        self._qdrant_client = client
        self._qdrant_store = vector_store
        self._qdrant_index = index
        self.backend = "qdrant"
        logger.info("RAG 向量库=Qdrant url=%s collection=%s", url, self.config.rag_collection)

    def _upsert_qdrant(self, documents: Sequence[Dict[str, Any]], vectors: Sequence[Sequence[float]]) -> None:
        """把已算好向量的分块写入 Qdrant；失败只告警，不影响本地存储。"""
        if self._qdrant_store is None:
            return
        try:
            from llama_index.core.schema import NodeRelationship, RelatedNodeInfo, TextNode
        except ImportError as exc:
            logger.warning("写入 Qdrant 需要 llama-index-core：%s", exc)
            return
        nodes = []
        for doc, vector in zip(documents, vectors):
            doc_id = str(doc.get("doc_id") or "")
            metadata = {
                "doc_id": doc_id,
                "title": doc.get("title", ""),
                "source": doc.get("source", ""),
                **(doc.get("metadata") or {}),
            }
            # 关键：设置 SOURCE 关系，否则 LlamaIndex 写入 Qdrant 时会把 payload 的 doc_id
            # 覆盖成 "None"（ref_doc_id 为空），导致按文档过滤/删除失效。
            relationships = (
                {NodeRelationship.SOURCE: RelatedNodeInfo(node_id=doc_id)} if doc_id else None
            )
            nodes.append(
                TextNode(
                    text=str(doc.get("content", "")),
                    id_=str(doc.get("chunk_id") or ""),
                    metadata=metadata,
                    embedding=list(vector),
                    relationships=relationships,
                )
            )
        try:
            self._qdrant_store.add(nodes)
            logger.info("已写入 Qdrant：%s 个分块", len(nodes))
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入 Qdrant 失败（本地存储不受影响）：%s", exc)

    # ------------------------------------------------------------------ 文档管理
    def list_documents(self) -> List[Dict[str, Any]]:
        """文档列表（本地 SQLite 聚合；chunks 文本始终存本地）。"""
        return self._local.list_documents()

    def delete_document(self, doc_id: str) -> Dict[str, Any]:
        """按 doc_id 删除文档：本地 chunks + Qdrant points。

        一致性策略：Qdrant 删除失败则不删本地（避免向量路继续返回已删文档）。
        """
        doc_id = str(doc_id or "").strip()
        document = self._local.get_document(doc_id)
        if document is None:
            return {"found": False, "doc_id": doc_id, "chunks": 0, "qdrant_deleted": False}
        qdrant_deleted = False
        if self._qdrant_client is not None:
            try:
                from qdrant_client.http import models as qmodels

                self._qdrant_client.delete(
                    collection_name=self.config.rag_collection,
                    points_selector=qmodels.Filter(
                        must=[
                            qmodels.FieldCondition(
                                key="doc_id", match=qmodels.MatchValue(value=doc_id)
                            )
                        ]
                    ),
                )
                qdrant_deleted = True
            except Exception as exc:  # noqa: BLE001
                try:
                    self._qdrant_store.delete(ref_doc_id=doc_id)
                    qdrant_deleted = True
                except Exception as exc2:  # noqa: BLE001
                    logger.error("删除 Qdrant 中文档 %s 失败：%s / %s", doc_id, exc, exc2)
                    return {
                        "found": True,
                        "doc_id": doc_id,
                        "chunks": 0,
                        "qdrant_deleted": False,
                        "error": f"Qdrant 删除失败：{exc2}",
                    }
        chunks = self._local.delete_by_doc_id(doc_id)
        return {
            "found": True,
            "doc_id": doc_id,
            "title": document.get("title", ""),
            "source": document.get("source", ""),
            "chunks": chunks,
            "qdrant_deleted": qdrant_deleted,
        }

    def rebuild_qdrant_from_local(self) -> Dict[str, Any]:
        """用本地已存向量重建 Qdrant（不重新调用 embedding）。

        用途：切换/修复 Qdrant 后端、修复 payload 结构等。
        注意：本地 SQLite 必须有向量；若本地无向量请改走完整 `--rebuild`。
        """
        if self._qdrant_client is None:
            return {"ok": False, "points": 0, "error": "Qdrant 未启用"}
        chunks = self._local.list_chunks()
        vectors = self._local.get_vectors()
        documents = [chunk for chunk in chunks if chunk["chunk_id"] in vectors]
        if not documents:
            return {"ok": False, "points": 0, "error": "本地向量库为空（或没有向量）"}
        try:
            self._qdrant_client.delete_collection(self.config.rag_collection)
        except Exception:  # noqa: BLE001 —— collection 可能本来就不存在
            pass
        self._rebuild_qdrant_objects()
        try:
            self._upsert_qdrant(documents, [vectors[chunk["chunk_id"]] for chunk in documents])
        except Exception as exc:  # noqa: BLE001
            logger.error("重建 Qdrant 失败：%s", exc)
            return {"ok": False, "points": 0, "error": str(exc)}
        return {"ok": True, "points": len(documents)}

    # ------------------------------------------------------------------ 向量化
    def _probe_embedding(self, *, ttl: float = 300.0) -> bool:
        """探测向量化是否可用（结果缓存 5 分钟，避免每次检索都试错）。

        除「能不能用」之外，还校验返回维度与已入库向量是否一致；
        不一致（例如换了模型但没重建向量库）视为不可用，降级为关键词检索。
        """
        now = time.time()
        if self._embedding_ok is not None and now - self._embedding_checked_at < ttl:
            return self._embedding_ok
        with self._lock:
            if self._embedding_ok is not None and now - self._embedding_checked_at < ttl:
                return self._embedding_ok
            try:
                vector = self.embeddings.embed_query("探测")
                stored_dim = int(self._local.count().get("dim") or 0)
                if stored_dim and vector and len(vector) != stored_dim:
                    raise EmbeddingUnavailable(
                        f"向量维度不一致：知识库为 {stored_dim} 维，服务返回 {len(vector)} 维"
                        "（换了模型需要重建向量库）"
                    )
                self._embedding_ok = True
                self._last_error = ""
                self._warn_if_store_model_mismatch()
            except EmbeddingUnavailable as exc:
                self._embedding_ok = False
                self._last_error = str(exc)
                logger.warning("向量化不可用，检索退化为关键词模式：%s", exc)
            self._embedding_checked_at = time.time()
            return self._embedding_ok

    def _active_embedding_model(self) -> str:
        """当前生效的 embedding 模型名（主/备实际使用的那一个）。"""
        last_model = getattr(self.embeddings, "last_model", None)
        if isinstance(last_model, str) and last_model:
            return last_model
        return str(self.config.embedding_model)

    def _warn_if_store_model_mismatch(self) -> None:
        """向量库的生成模型与当前查询 embedding 模型不一致时告警（一次）。"""
        if self._model_mismatch_warned:
            return
        stored_model = self._local.get_meta("embedding_model")
        active_model = self._active_embedding_model()
        if stored_model and active_model and stored_model != active_model:
            self._model_mismatch_warned = True
            logger.warning(
                "向量库由 %s 生成，当前查询向量来自 %s，二者向量空间不同，检索质量可能下降；"
                "请重建向量库（--rebuild）",
                stored_model,
                active_model,
            )

    def _embed(self, texts: Sequence[str]) -> Optional[List[List[float]]]:
        if not texts or not self._probe_embedding():
            return None
        try:
            return self.embeddings.embed_documents(list(texts))
        except EmbeddingUnavailable as exc:
            logger.warning("向量化失败，本次检索/灌库退化为关键词模式：%s", exc)
            self._embedding_ok = False
            return None

    # ------------------------------------------------------------------ 检索
    def _get_bm25_index(self) -> Optional[BM25Index]:
        """按需构建 / 复用 BM25 索引（数据版本变化时重建）。"""
        version = self._local.version
        with self._bm25_lock:
            if self._bm25_index is not None and self._bm25_version == version:
                return self._bm25_index
            chunks = self._local.list_chunks()
            if not chunks:
                self._bm25_index = None
                self._bm25_version = version
                return None
            nodes = [self._chunk_to_text_node(chunk) for chunk in chunks]
            try:
                self._bm25_index = BM25Index(nodes)
            except Exception as exc:  # noqa: BLE001
                logger.warning("BM25 索引构建失败，降级为纯向量检索：%s", exc)
                self._bm25_index = None
            self._bm25_version = version
            return self._bm25_index

    @staticmethod
    def _chunk_to_text_node(chunk: Dict[str, Any]) -> Any:
        """把存储里的分块转成 LlamaIndex TextNode（BM25 用）。"""
        from llama_index.core.schema import TextNode

        metadata = {
            "doc_id": chunk.get("doc_id", ""),
            "title": chunk.get("title", ""),
            "source": chunk.get("source", ""),
            **(chunk.get("metadata") or {}),
        }
        return TextNode(text=chunk.get("content", ""), id_=chunk.get("chunk_id", ""), metadata=metadata)

    def _build_retriever(self, fetch_limit: int, vector_ok: bool) -> Any:
        """根据检索模式与向量可用性组装 LlamaIndex 检索器。"""
        mode = self._retrieval_mode
        if mode not in {"hybrid", "vector", "keyword"}:
            mode = "hybrid"
        vector: Any = None
        if vector_ok and mode in {"hybrid", "vector"}:
            top_k = max(int(getattr(self.config, "rag_similarity_top_k", 15)), fetch_limit)
            if self.backend == "qdrant" and self._qdrant_index is not None:
                vector = QdrantVectorRetriever(self._qdrant_index, top_k=top_k)
            else:
                vector = VectorRetriever(
                    store=self._local, embed_model=self.embed_model, top_k=top_k
                )
        bm25: Optional[BM25Retriever] = None
        if mode in {"hybrid", "keyword"} or vector is None:
            bm25_index = self._get_bm25_index()
            if bm25_index is not None and bm25_index.nodes:
                bm25 = BM25Retriever(
                    bm25_index,
                    top_k=max(int(getattr(self.config, "rag_sparse_top_k", 20)), fetch_limit),
                )
        if mode == "vector":
            return vector or bm25
        if mode == "keyword":
            return bm25 or vector
        if vector is not None and bm25 is not None:
            return HybridRetriever(
                vector,
                bm25,
                rrf_k=int(getattr(self.config, "rag_rrf_k", 60)),
                fused_top_k=fetch_limit,
                vector_weight=float(getattr(self.config, "rag_vector_weight", 1.0)),
                sparse_weight=float(getattr(self.config, "rag_sparse_weight", 1.0)),
            )
        return vector or bm25

    @staticmethod
    def _to_record(node_with_score: NodeWithScore) -> Dict[str, Any]:
        node = node_with_score.node
        metadata = dict(getattr(node, "metadata", None) or {})
        return {
            "doc_id": str(metadata.get("doc_id", "")),
            "title": str(metadata.get("title", "")),
            "source": str(metadata.get("source", "")),
            "snippet": str(getattr(node, "text", "") or ""),
            "score": round(float(node_with_score.score or 0.0), 4),
            "metadata": metadata,
            "chunk_id": str(getattr(node, "node_id", "") or ""),
        }

    @staticmethod
    def _keep_record(
        record: Dict[str, Any],
        *,
        year: Optional[int],
        batch: Optional[str],
        province: Optional[str],
        category: Optional[str],
    ) -> bool:
        """宽松元数据过滤：缺省或「全国/通用」视为通用，始终保留。"""
        md = record.get("metadata") or {}
        p = md.get("province")
        if province is not None and p not in (None, "", "全国", "通用"):
            if p != province:
                return False
        c = md.get("art_category")
        if category is not None and c not in (None, ""):
            if c != category:
                return False
        # year：只对官方逐年数据生效，通用方法/政策文档不按年过滤
        if year is not None and md.get("source_type") == "official":
            y = md.get("year")
            if y not in (None, "") and str(y) != str(year):
                return False
        b = md.get("batch")
        if batch is not None and b not in (None, ""):
            if b != batch:
                return False
        return True

    def _maybe_rerank(self, query: str, records: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
        """可选重排：仅当配置了 rag_reranker_provider=dashscope 时调用。"""
        provider = str(getattr(self.config, "rag_reranker_provider", "") or "").strip().lower()
        if provider != "dashscope" or not records:
            return records
        api_key = getattr(self.config, "embedding_fallback_api_key", "") or self.config.api_key
        if not api_key:
            logger.warning("未配置 DashScope Key，跳过重排")
            return records
        url = str(getattr(self.config, "dashscope_rerank_url", "") or DASHSCOPE_RERANK_URL)
        model = str(getattr(self.config, "rag_reranker_model", "") or "qwen3.7-text-rerank")
        top_n = min(limit, len(records))
        payload = {
            "model": model,
            "input": {"query": query, "documents": [r.get("snippet", "") for r in records]},
            "parameters": {"return_documents": False, "top_n": top_n},
        }
        try:
            with httpx.Client(timeout=15) as client:
                response = client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=payload,
                )
            if response.status_code != 200:
                logger.warning("重排失败 HTTP %s，回退检索分数排序", response.status_code)
                return records
            body = response.json()
        except Exception as exc:  # noqa: BLE001
            logger.warning("重排请求失败，回退检索分数排序：%s", exc)
            return records
        ranked: List[Dict[str, Any]] = []
        for item in (body.get("output") or {}).get("results", []):
            index = item.get("index")
            if not isinstance(index, int) or not 0 <= index < len(records):
                continue
            record = dict(records[index])
            record["score"] = round(float(item.get("relevance_score") or 0.0), 4)
            ranked.append(record)
        return ranked or records

    def search(
        self,
        query: str,
        k: Optional[int] = None,
        *,
        year: Optional[int] = None,
        batch: Optional[str] = None,
        province: Optional[str] = None,
        category: Optional[str] = None,
        use_embedding: bool = True,
    ) -> List[Dict[str, Any]]:
        """检索本地知识库，返回统一结构的记录列表。

        `year` / `batch` / `province` / `category` 为**宽松**元数据过滤：
          * province：文档缺省或标「全国/通用」视为通用，始终保留；否则需精确匹配；
          * category：文档缺 `art_category` 视为通用，保留；否则需精确匹配；
          * year：仅对 `source_type == "official"`（官方逐年数据）生效，
            通用方法/政策文档（seed 等）不按年过滤；官方文档缺年份则保留。

        `use_embedding=False` 时跳过向量检索，只走 BM25（闲聊等场景，快）。
        """
        query = (query or "").strip()
        if not query:
            return []
        if self._local.count()["chunks"] == 0:
            return []
        limit = max(1, int(k or self.config.rag_top_k))
        filters_active = any(v is not None for v in (year, batch, province, category))
        # 有过滤时先多取候选，过滤后再截断，避免「先取 top-k 再过滤」导致结果过少
        fetch_limit = limit * 3 if filters_active else limit
        vector_ok = bool(
            use_embedding
            and self._retrieval_mode != "keyword"
            and self._probe_embedding()
        )
        retriever = self._build_retriever(fetch_limit, vector_ok)
        if retriever is None:
            return []
        try:
            nodes = retriever.retrieve(QueryBundle(query_str=query))
        except Exception as exc:  # noqa: BLE001
            logger.warning("LlamaIndex 检索失败，返回空结果：%s", exc)
            nodes = []
        records = [self._to_record(item) for item in nodes]
        if filters_active:
            records = [
                r
                for r in records
                if self._keep_record(
                    r, year=year, batch=batch, province=province, category=category
                )
            ]
        records = self._maybe_rerank(query, records, limit)
        cutoff = float(getattr(self.config, "rag_score_cutoff", 0.0) or 0.0)
        if cutoff > 0.0:
            records = [r for r in records if float(r.get("score") or 0.0) >= cutoff]
        return records[:limit]

    def search_text(self, query: str, k: Optional[int] = None) -> str:
        """把检索结果拼成给模型看的文本。"""
        records = self.search(query, k)
        if not records:
            return "未找到相关信息。"
        lines: List[str] = []
        for index, record in enumerate(records, start=1):
            lines.append(
                f"[{index}] 标题：{record['title']}（来源：{record['source']}｜相关度：{record['score']}）\n"
                f"{record['snippet']}"
            )
        return "\n\n".join(lines)

    # ------------------------------------------------------------------ 灌库
    def ingest_documents(self, documents: Sequence[Dict[str, Any]]) -> Dict[str, int]:
        """写入已经切分好的分块；每项 {doc_id,title,source,content,metadata}。

        一次性对所有分块向量化（内部按批），失败则存纯文本（关键词检索仍可用）。
        """
        documents = [dict(doc) for doc in documents if str(doc.get("content") or "").strip()]
        if not documents:
            return {"documents": 0, "chunks": 0}
        # 预分配 chunk_id：本地 SQLite 与 Qdrant 使用同一 ID，便于对齐/删除
        for doc in documents:
            if not doc.get("chunk_id"):
                doc["chunk_id"] = uuid.uuid4().hex
        vectors = self._embed([str(doc["content"]) for doc in documents])
        written = self._local.add_chunks(documents, vectors)
        if vectors is not None and written and self._qdrant_store is not None:
            self._upsert_qdrant(documents, vectors)
        if vectors is not None and written:
            active_model = self._active_embedding_model()
            try:
                self._local.set_meta("embedding_model", active_model)
            except Exception as exc:  # noqa: BLE001
                logger.debug("写入 embedding 模型元数据失败：%s", exc)
            if getattr(self.embeddings, "last_mode", "primary") == "fallback":
                logger.warning(
                    "本次向量由备用 embedding（%s）生成（主服务不可用）；"
                    "主服务恢复后建议重建向量库（--rebuild）以保持查询/入库向量同模型",
                    active_model,
                )
        return {
            "documents": len({str(doc.get("doc_id", "")) for doc in documents}),
            "chunks": written,
        }

    def ingest_text(
        self,
        text: str,
        *,
        source: str,
        title: str = "",
        doc_id: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, int]:
        """切分并写入一段文本。"""
        chunks = split_text(text, self.config.rag_chunk_size, self.config.rag_chunk_overlap)
        documents = [
            {
                "doc_id": doc_id or source,
                "title": title or Path(source).stem,
                "source": source,
                "content": chunk,
                "metadata": {**(metadata or {}), "chunk_index": index, "chunk_total": len(chunks)},
            }
            for index, chunk in enumerate(chunks)
        ]
        return self.ingest_documents(documents)

    def ingest_paths(self, paths: Iterable[str | Path], *, rebuild: bool = False) -> Dict[str, Any]:
        """灌入 Markdown / 文本文件或目录（全部文件收集完后一次性向量化）。"""
        files: List[Path] = []
        for raw in paths:
            path = Path(raw)
            if path.is_dir():
                files.extend(sorted(path.rglob("*.md")))
                files.extend(sorted(path.rglob("*.markdown")))
                files.extend(sorted(path.rglob("*.txt")))
            elif path.is_file():
                files.append(path)
        if not files:
            return {"files": 0, "documents": 0, "chunks": 0, "skipped": [], "rebuild": rebuild}

        if rebuild:
            self.reset()
        all_documents: List[Dict[str, Any]] = []
        skipped: List[str] = []
        for file in files:
            try:
                raw = file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                logger.warning("读取失败，跳过 %s：%s", file, exc)
                skipped.append(str(file))
                continue
            metadata, body = parse_front_matter(raw)
            title = str(metadata.get("title") or file.stem)
            doc_id = str(metadata.get("doc_id") or file.stem)
            chunks = split_text(body, self.config.rag_chunk_size, self.config.rag_chunk_overlap)
            base_metadata = {
                key: value for key, value in metadata.items() if key not in {"title", "doc_id"}
            }
            for index, chunk in enumerate(chunks):
                all_documents.append(
                    {
                        "doc_id": doc_id,
                        "title": title,
                        "source": str(file),
                        "content": chunk,
                        "metadata": {
                            **base_metadata,
                            "chunk_index": index,
                            "chunk_total": len(chunks),
                        },
                    }
                )
        result = self.ingest_documents(all_documents)
        return {
            "files": len(files),
            "documents": len(files) - len(skipped),
            "chunks": result["chunks"],
            "skipped": skipped,
            "rebuild": rebuild,
        }

    def reset(self) -> int:
        removed = self._local.reset()
        if self._qdrant_client is not None:
            try:
                self._qdrant_client.delete_collection(self.config.rag_collection)
                logger.info("已清空 Qdrant collection=%s", self.config.rag_collection)
            except Exception as exc:  # noqa: BLE001
                logger.warning("清空 Qdrant collection 失败：%s", exc)
            self._rebuild_qdrant_objects()
        if isinstance(self.embeddings, FallbackEmbeddingClient):
            self.embeddings.reset_dim()
        self._embedding_ok = None
        self._embedding_checked_at = 0.0
        self._model_mismatch_warned = False
        with self._bm25_lock:
            self._bm25_index = None
            self._bm25_version = -1
        return removed

    def _rebuild_qdrant_objects(self) -> None:
        """Qdrant collection 被删除后，重建 vector store / index 对象（避免缓存失效）。"""
        try:
            from llama_index.core import VectorStoreIndex
            from llama_index.vector_stores.qdrant import QdrantVectorStore

            store = QdrantVectorStore(
                client=self._qdrant_client,
                collection_name=self.config.rag_collection,
            )
            self._qdrant_store = store
            self._qdrant_index = VectorStoreIndex.from_vector_store(
                store, embed_model=self.embed_model
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("重建 Qdrant 向量存储对象失败：%s", exc)
            self._qdrant_store = None
            self._qdrant_index = None

    # ------------------------------------------------------------------ 统计
    def stats(self) -> Dict[str, Any]:
        info: Dict[str, Any] = {
            "backend": self.backend,
            "engine": "llamaindex",
            "retrieval_mode": self._retrieval_mode,
            "collection": self.config.rag_collection,
            "vector_store": self.backend,
            "embedding_model": self.config.embedding_model,
            "embedding_base_url": self.embeddings.base_url,
            "embedding_fallback_base_url": getattr(self.embeddings, "fallback_base_url", ""),
            "embedding_ok": (
                bool(self._embedding_ok)
                if self._embedding_ok is not None
                else self.embeddings.configured
            ),
            "dim": self.embeddings.dim or 0,
            "store_embedding_model": self._local.get_meta("embedding_model"),
            "documents": 0,
            "chunks": 0,
            "available": True,
            "last_error": self._last_error,
        }
        counts = self._local.count()
        info.update(
            {
                "documents": counts["documents"],
                "chunks": counts["chunks"],
                "vectorized": counts["vectorized"],
                "dim": counts["dim"] or info["dim"],
            }
        )
        if self._qdrant_client is not None:
            try:
                info["qdrant_points"] = int(
                    self._qdrant_client.count(self.config.rag_collection, exact=True).count
                )
            except Exception:  # noqa: BLE001 —— collection 尚未创建或 Qdrant 暂时不可用
                info["qdrant_points"] = 0
        return info

    def health(self) -> Dict[str, Any]:
        stats = self.stats()
        embedding = self.embeddings.health()
        return {
            "ok": True,
            "backend": stats["backend"],
            "engine": "llamaindex",
            "retrieval_mode": stats["retrieval_mode"],
            "chunks": stats["chunks"],
            "documents": stats["documents"],
            "embedding_ok": embedding["ok"],
            "embedding_model": stats["embedding_model"],
            "embedding_base_url": stats.get("embedding_base_url", ""),
            "embedding_fallback_base_url": stats.get("embedding_fallback_base_url", ""),
            "embedding_mode": embedding.get("mode", ""),
            "store_embedding_model": stats.get("store_embedding_model", ""),
            "vector_store": stats["backend"],
            "qdrant_points": stats.get("qdrant_points", 0),
            "dim": embedding["dim"] or stats["dim"],
            "error": embedding["error"] or stats["last_error"],
        }


# --------------------------------------------------------------------------- #
# 进程级单例
# --------------------------------------------------------------------------- #
_RAG_SYSTEM: Optional[RAGSystem] = None
_RAG_LOCK = threading.Lock()


def init_rag_system(config: AppConfig, *, force: bool = False) -> RAGSystem:
    """初始化（或复用）进程级 RAG 单例。"""
    global _RAG_SYSTEM
    with _RAG_LOCK:
        if _RAG_SYSTEM is None or force:
            _RAG_SYSTEM = RAGSystem(config)
        return _RAG_SYSTEM


def get_rag_system(config: Optional[AppConfig] = None) -> Optional[RAGSystem]:
    """取进程级 RAG 单例（未初始化且给了配置时按需初始化）。"""
    global _RAG_SYSTEM
    if _RAG_SYSTEM is None and config is not None:
        return init_rag_system(config)
    return _RAG_SYSTEM


__all__ = [
    "RAGSystem",
    "init_rag_system",
    "get_rag_system",
    "split_text",
    "parse_front_matter",
]
