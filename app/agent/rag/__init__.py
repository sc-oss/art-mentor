"""RAG 子包：LlamaIndex 混合检索（向量 + BM25 RRF）+ 主备 embedding + 本地存储。"""

from .core import RAGSystem, get_rag_system, init_rag_system, parse_front_matter, split_text
from .embeddings import EmbeddingClient, EmbeddingUnavailable
from .local_store import LocalVectorStore

__all__ = [
    "RAGSystem",
    "get_rag_system",
    "init_rag_system",
    "split_text",
    "parse_front_matter",
    "EmbeddingClient",
    "EmbeddingUnavailable",
    "LocalVectorStore",
]
