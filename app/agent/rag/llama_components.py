"""LlamaIndex 检索组件：Embedding 适配、BM25、向量检索与加权 RRF 混合检索。

设计：
  * Embedding 走 `PlatformEmbedding`（LlamaIndex `BaseEmbedding` 子类），内部包装
    `FallbackEmbeddingClient` —— 保留「主 bge-m3(本地 Ollama) → 备 DashScope v3 → 关键词兜底」链路；
  * 向量存储仍用 `LocalVectorStore`（SQLite），保证无 embedding 时也能存文本、走关键词；
  * BM25 用 jieba 分词 + 内存倒排索引（参考 company_rag 的实现）；
  * `HybridRetriever` 用加权 RRF 融合两条召回，输出统一的 `NodeWithScore`。
"""

from __future__ import annotations

import asyncio
import heapq
import logging
import math
import re
import threading
from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import jieba
from llama_index.core.bridge.pydantic import PrivateAttr
from llama_index.core.embeddings import BaseEmbedding
from llama_index.core.retrievers import BaseRetriever
from llama_index.core.schema import NodeWithScore, QueryBundle, TextNode

logger = logging.getLogger("art_mentor.rag.llama")

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_EN_RE = re.compile(r"[a-zA-Z0-9]+")


# --------------------------------------------------------------------------- #
# Embedding 适配
# --------------------------------------------------------------------------- #
class PlatformEmbedding(BaseEmbedding):
    """把项目的 `FallbackEmbeddingClient` 适配成 LlamaIndex `BaseEmbedding`。"""

    _client: Any = PrivateAttr()

    def __init__(self, client: Any, model_name: str = "unknown", **kwargs: Any) -> None:
        super().__init__(model_name=model_name, **kwargs)
        self._client = client

    @classmethod
    def class_name(cls) -> str:  # pragma: no cover - llama_index 约定
        return "PlatformEmbedding"

    def _get_query_embedding(self, query: str) -> List[float]:
        return self._client.embed_query(query)

    def _get_text_embedding(self, text: str) -> List[float]:
        return self._client.embed_query(text)

    def _get_text_embeddings(self, texts: List[str]) -> List[List[float]]:
        return self._client.embed_documents(texts)

    async def _aget_query_embedding(self, query: str) -> List[float]:
        return await asyncio.to_thread(self._client.embed_query, query)

    async def _aget_text_embedding(self, text: str) -> List[float]:
        return await asyncio.to_thread(self._client.embed_query, text)


# --------------------------------------------------------------------------- #
# BM25
# --------------------------------------------------------------------------- #
class BM25Index:
    """jieba 分词的内存 BM25 索引。"""

    def __init__(
        self,
        nodes: Sequence[TextNode],
        *,
        k1: float = 1.5,
        b: float = 0.75,
        jieba_mode: str = "lcut",
    ) -> None:
        if k1 <= 0:
            raise ValueError(f"k1 必须为正数，当前={k1}")
        if not 0.0 <= b <= 1.0:
            raise ValueError(f"b 必须在 [0, 1] 之间，当前={b}")
        if jieba_mode not in ("lcut", "cut_for_search"):
            raise ValueError(f"不支持的分词模式: {jieba_mode}")
        self.nodes: List[TextNode] = [n for n in nodes if isinstance(n, TextNode)]
        self.k1 = k1
        self.b = b
        self.jieba_mode = jieba_mode
        self._postings: Dict[str, List[Tuple[int, int]]] = {}
        self._idf: Dict[str, float] = {}
        self._doc_lengths: List[int] = []
        self._avg_dl: float = 1.0
        self._num_docs: int = 0
        self._build()

    def _tokenize(self, text: str) -> List[str]:
        text = re.sub(r"[^\u4e00-\u9fa5a-zA-Z0-9]", " ", text or "")
        cut_fn = jieba.lcut if self.jieba_mode == "lcut" else jieba.cut_for_search
        zh_tokens = [t for t in cut_fn(text) if _CJK_RE.search(t)]
        en_tokens = _EN_RE.findall(text)
        return [t.lower() for t in zh_tokens + en_tokens if t.strip()]

    def _build(self) -> None:
        postings: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
        doc_lengths: List[int] = []
        for doc_idx, node in enumerate(self.nodes):
            tokens = self._tokenize(node.text or "")
            tf = Counter(tokens)
            doc_lengths.append(len(tokens))
            for term, freq in tf.items():
                postings[term].append((doc_idx, freq))

        num_docs = len(self.nodes)
        total_len = sum(doc_lengths)
        self._avg_dl = total_len / num_docs if (num_docs > 0 and total_len > 0) else 1.0
        idf: Dict[str, float] = {}
        for term, posting_list in postings.items():
            df = len(posting_list)
            idf[term] = math.log((num_docs - df + 0.5) / (df + 0.5) + 1.0)
        self._postings = dict(postings)
        self._idf = idf
        self._doc_lengths = doc_lengths
        self._num_docs = num_docs

    def search(self, query: str, top_k: int = 20) -> List[NodeWithScore]:
        query_tokens = list(dict.fromkeys(self._tokenize(query)))
        if not query_tokens or not self.nodes:
            return []
        scores: Dict[int, float] = defaultdict(float)
        for term in query_tokens:
            posting_list = self._postings.get(term)
            if not posting_list:
                continue
            idf = self._idf[term]
            for doc_idx, freq in posting_list:
                dl = self._doc_lengths[doc_idx]
                denom = freq + self.k1 * (1.0 - self.b + self.b * dl / self._avg_dl)
                scores[doc_idx] += idf * (freq * (self.k1 + 1.0)) / denom
        if not scores:
            return []
        top_items = heapq.nlargest(min(top_k, len(scores)), scores.items(), key=lambda kv: kv[1])
        return [
            NodeWithScore(node=self.nodes[idx], score=float(score))
            for idx, score in top_items
            if score > 0.0
        ]


class BM25Retriever(BaseRetriever):
    """LlamaIndex 风格的 BM25 检索器。"""

    _index: Any = PrivateAttr()
    _top_k: int = PrivateAttr()

    def __init__(self, index: BM25Index, top_k: int = 20) -> None:
        super().__init__()
        self._index = index
        self._top_k = top_k

    def _retrieve(self, query_bundle: QueryBundle) -> List[NodeWithScore]:
        return self._index.search(query_bundle.query_str, self._top_k)

    async def _aretrieve(self, query_bundle: QueryBundle) -> List[NodeWithScore]:
        return await asyncio.to_thread(self._retrieve, query_bundle)


# --------------------------------------------------------------------------- #
# 向量检索
# --------------------------------------------------------------------------- #
class VectorRetriever(BaseRetriever):
    """对 `LocalVectorStore` 的纯向量（余弦相似度）检索封装。"""

    _store: Any = PrivateAttr()
    _embed_model: Any = PrivateAttr()
    _top_k: int = PrivateAttr()

    def __init__(self, store: Any, embed_model: Any, top_k: int = 15) -> None:
        super().__init__()
        self._store = store
        self._embed_model = embed_model
        self._top_k = top_k

    def _retrieve(self, query_bundle: QueryBundle) -> List[NodeWithScore]:
        try:
            vector = self._embed_model.get_query_embedding(query_bundle.query_str)
        except Exception as exc:  # noqa: BLE001 —— 向量化不可用不应打断检索
            logger.warning("向量检索：query 向量化失败，跳过向量路：%s", exc)
            return []
        rows = self._store.search_vector(vector, limit=self._top_k)
        nodes: List[NodeWithScore] = []
        for row in rows:
            metadata = {
                "doc_id": row.get("doc_id", ""),
                "title": row.get("title", ""),
                "source": row.get("source", ""),
                **(row.get("metadata") or {}),
            }
            node = TextNode(text=row.get("content", ""), id_=row.get("chunk_id", ""), metadata=metadata)
            nodes.append(NodeWithScore(node=node, score=float(row.get("score", 0.0))))
        return nodes

    async def _aretrieve(self, query_bundle: QueryBundle) -> List[NodeWithScore]:
        return await asyncio.to_thread(self._retrieve, query_bundle)


# --------------------------------------------------------------------------- #
# 混合检索（加权 RRF）
# --------------------------------------------------------------------------- #
class QdrantVectorRetriever(BaseRetriever):
    """用 LlamaIndex `VectorStoreIndex(Qdrant)` 做向量检索（Qdrant 后端的向量路）。"""

    _index: Any = PrivateAttr()
    _top_k: int = PrivateAttr()

    def __init__(self, index: Any, top_k: int = 15) -> None:
        super().__init__()
        self._index = index
        self._top_k = top_k

    def _retrieve(self, query_bundle: QueryBundle) -> List[NodeWithScore]:
        try:
            retriever = self._index.as_retriever(similarity_top_k=self._top_k)
            return retriever.retrieve(query_bundle)
        except Exception as exc:  # noqa: BLE001 —— Qdrant 异常不应打断检索
            logger.warning("Qdrant 向量检索失败，跳过向量路：%s", exc)
            return []

    async def _aretrieve(self, query_bundle: QueryBundle) -> List[NodeWithScore]:
        return await asyncio.to_thread(self._retrieve, query_bundle)


# --------------------------------------------------------------------------- #
# 混合检索（加权 RRF）
# --------------------------------------------------------------------------- #


class HybridRetriever(BaseRetriever):
    """向量 + BM25 的加权 RRF 混合检索器。"""

    _vector_retriever: BaseRetriever = PrivateAttr()
    _bm25_retriever: Optional[BaseRetriever] = PrivateAttr(default=None)
    _rrf_k: int = PrivateAttr()
    _fused_top_k: int = PrivateAttr()
    _weights: Tuple[float, float] = PrivateAttr()

    def __init__(
        self,
        vector_retriever: BaseRetriever,
        bm25_retriever: Optional[BaseRetriever] = None,
        *,
        rrf_k: int = 60,
        fused_top_k: int = 15,
        vector_weight: float = 1.0,
        sparse_weight: float = 1.0,
    ) -> None:
        super().__init__()
        self._vector_retriever = vector_retriever
        self._bm25_retriever = bm25_retriever
        self._rrf_k = rrf_k
        self._fused_top_k = fused_top_k
        self._weights = (vector_weight, sparse_weight)

    @staticmethod
    def _minmax_normalize(results: List[NodeWithScore]) -> Dict[str, float]:
        if not results:
            return {}
        scores = [float(r.score or 0.0) for r in results]
        lo, hi = min(scores), max(scores)
        if hi <= 0.0:
            return {r.node.node_id: 0.0 for r in results}
        span = hi - lo
        if span <= 0.0:
            return {r.node.node_id: 1.0 for r in results}
        return {r.node.node_id: (float(r.score or 0.0) - lo) / span for r in results}

    def _rrf_fusion(
        self,
        vector_results: List[NodeWithScore],
        bm25_results: List[NodeWithScore],
    ) -> List[NodeWithScore]:
        vec_norm = self._minmax_normalize(vector_results)
        bm25_norm = self._minmax_normalize(bm25_results)
        rrf_scores: Dict[str, float] = defaultdict(float)
        node_map: Dict[str, Any] = {}
        for rank, result in enumerate(vector_results):
            nid = result.node.node_id
            node_map.setdefault(nid, result.node)
            rrf_scores[nid] += self._weights[0] / (self._rrf_k + rank + 1)
        for rank, result in enumerate(bm25_results):
            nid = result.node.node_id
            node_map.setdefault(nid, result.node)
            rrf_scores[nid] += self._weights[1] / (self._rrf_k + rank + 1)
        ordered = heapq.nlargest(self._fused_top_k, rrf_scores.items(), key=lambda kv: kv[1])
        return [
            NodeWithScore(
                node=node_map[nid],
                score=vec_norm.get(nid, bm25_norm.get(nid, 0.0)),
            )
            for nid, _ in ordered
        ]

    def _retrieve(self, query_bundle: QueryBundle) -> List[NodeWithScore]:
        try:
            vector_results = self._vector_retriever.retrieve(query_bundle)
        except Exception as exc:  # noqa: BLE001
            logger.warning("混合检索：向量路失败，仅用 BM25：%s", exc)
            vector_results = []
        bm25_results: List[NodeWithScore] = []
        if self._bm25_retriever is not None:
            try:
                bm25_results = self._bm25_retriever.retrieve(query_bundle)
            except Exception as exc:  # noqa: BLE001
                logger.warning("混合检索：BM25 路失败，仅用向量：%s", exc)
        logger.debug("混合检索：向量 %s 条, BM25 %s 条", len(vector_results), len(bm25_results))
        return self._rrf_fusion(vector_results, bm25_results)

    async def _aretrieve(self, query_bundle: QueryBundle) -> List[NodeWithScore]:
        return await asyncio.to_thread(self._retrieve, query_bundle)


__all__ = [
    "PlatformEmbedding",
    "BM25Index",
    "BM25Retriever",
    "VectorRetriever",
    "QdrantVectorRetriever",
    "HybridRetriever",
]
