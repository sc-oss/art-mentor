"""RAG 系统：本地知识库的检索与灌库。

两套后端，接口完全一致：
  * milvus：`ENABLE_MILVUS=true` + `MILVUS_HOST` 可达时使用，适合大规模数据；
  * local ：默认后端，SQLite + NumPy 本地向量检索（无需任何外部服务）。

向量化统一走 `EmbeddingClient`（DashScope text-embedding-v1，1536 维）；
向量化不可用时自动切换为关键词检索，不会抛异常打断主流程。
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from ..config import AppConfig
from .embeddings import EmbeddingClient, EmbeddingUnavailable, FallbackEmbeddingClient, normalize_embedding_url
from .local_store import LocalVectorStore

logger = logging.getLogger("art_mentor.rag")

DEFAULT_SEPARATORS = ["\n\n", "\n", "。", "！", "？", "；", "，", " ", ""]


def split_text(text: str, chunk_size: int = 500, chunk_overlap: int = 50) -> List[str]:
    """切分文本：优先用 langchain 的递归切分器，缺失时退化为段落切分。"""
    text = (text or "").strip()
    if not text:
        return []
    try:
        from langchain_text_splitters import RecursiveCharacterTextSplitter

        splitter = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            length_function=len,
            separators=DEFAULT_SEPARATORS,
        )
        return [chunk for chunk in splitter.split_text(text) if chunk.strip()]
    except ImportError:  # pragma: no cover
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
        if "," in value and not value.startswith("["):
            metadata[key] = [item.strip() for item in value.split(",") if item.strip()]
        else:
            metadata[key] = value
    return metadata, "\n".join(lines[end_index + 1 :]).lstrip("\n")


def _tcp_ok(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class RAGSystem:
    """本地知识库门面。"""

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
        self._lock = threading.Lock()
        self._embedding_ok: Optional[bool] = None
        self._embedding_checked_at: float = 0.0
        self._last_error: str = ""
        self.backend = "local"
        self._milvus = None
        self._local: Optional[LocalVectorStore] = None

        backend = (force_backend or ("milvus" if config.enable_milvus and config.milvus_host else "local")).lower()
        if backend == "milvus":
            self._milvus = self._try_milvus()
            self.backend = "milvus" if self._milvus is not None else "local"
        if self.backend == "local":
            self._local = LocalVectorStore(config.vector_dir / "rag.sqlite3")
        logger.info(
            "RAG 后端=%s collection=%s 向量模型=%s",
            self.backend,
            config.rag_collection,
            config.embedding_model,
        )

    # ------------------------------------------------------------------ Milvus
    def _try_milvus(self) -> Any:
        host, port = self.config.milvus_host, int(self.config.milvus_port)
        if not _tcp_ok(host, port):
            logger.warning("Milvus %s:%s 不可达，RAG 降级为本地向量库", host, port)
            self._last_error = f"Milvus {host}:{port} 不可达"
            return None
        try:
            from langchain_milvus import Milvus

            store = Milvus(
                embedding_function=_EmbeddingAdapter(self.embeddings),
                collection_name=self.config.rag_collection,
                connection_args={"uri": f"http://{host}:{port}"},
                auto_id=True,
            )
            store.similarity_search("健康检查", k=1)
            logger.info("Milvus 连接成功：%s:%s/%s", host, port, self.config.rag_collection)
            return store
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"{type(exc).__name__}: {exc}"
            logger.warning("Milvus 初始化失败，RAG 降级为本地向量库：%s", exc)
            return None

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
                stored_dim = 0
                if self._local is not None:
                    try:
                        stored_dim = int(self._local.count().get("dim") or 0)
                    except Exception:  # noqa: BLE001
                        stored_dim = 0
                if stored_dim and vector and len(vector) != stored_dim:
                    raise EmbeddingUnavailable(
                        f"向量维度不一致：知识库为 {stored_dim} 维，服务返回 {len(vector)} 维"
                        "（换了模型需要重建向量库）"
                    )
                self._embedding_ok = True
                self._last_error = ""
            except EmbeddingUnavailable as exc:
                self._embedding_ok = False
                self._last_error = str(exc)
                logger.warning("向量化不可用，检索退化为关键词模式：%s", exc)
            self._embedding_checked_at = time.time()
            return self._embedding_ok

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
        用于保证「主年」不被参考年混入，同时不误伤通用知识文档。

        `use_embedding=False` 时跳过向量化，走纯关键词检索：
        适合闲聊等对精度要求不高、又不想等待向量化服务（可能慢/不可用）的场景。
        """
        query = (query or "").strip()
        if not query:
            return []
        limit = max(1, int(k or self.config.rag_top_k))
        filters_active = any(v is not None for v in (year, batch, province, category))
        # 有过滤时先多取候选，过滤后再截断，避免「先取 top-k 再过滤」导致结果过少
        fetch_limit = limit * 3 if filters_active else limit
        if use_embedding and self.backend == "milvus" and self._milvus is not None:
            records = self._search_milvus(query, fetch_limit)
        else:
            records = self._search_local(query, fetch_limit, use_embedding=use_embedding)
        if filters_active:
            def _md(r: Dict[str, Any]) -> Dict[str, Any]:
                return r.get("metadata") or {}

            def _keep(r: Dict[str, Any]) -> bool:
                md = _md(r)
                # province：缺省或「全国/通用」→ 保留；否则精确匹配
                p = md.get("province")
                if province is not None and p not in (None, "", "全国", "通用"):
                    if p != province:
                        return False
                # category：缺省 → 保留；否则按 art_category 精确匹配
                c = md.get("art_category")
                if category is not None and c not in (None, ""):
                    if c != category:
                        return False
                # year：只对官方逐年数据生效，通用文档不按年过滤
                if year is not None and md.get("source_type") == "official":
                    y = md.get("year")
                    if y not in (None, "") and str(y) != str(year):
                        return False
                # batch：缺省 → 保留；否则精确匹配
                b = md.get("batch")
                if batch is not None and b not in (None, ""):
                    if b != batch:
                        return False
                return True

            records = [r for r in records if _keep(r)][:limit]
        return records

    def _search_milvus(self, query: str, limit: int) -> List[Dict[str, Any]]:
        try:
            hits = self._milvus.similarity_search_with_score(query, k=limit)  # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Milvus 检索失败，本次回退本地向量库：%s", exc)
            if self._local is None:
                self._local = LocalVectorStore(self.config.vector_dir / "rag.sqlite3")
            return self._search_local(query, limit)
        records: List[Dict[str, Any]] = []
        for document, score in hits:
            metadata = dict(document.metadata or {})
            records.append(
                {
                    "doc_id": metadata.get("doc_id", ""),
                    "title": metadata.get("title") or Path(str(metadata.get("source", ""))).name,
                    "source": metadata.get("source", ""),
                    "snippet": document.page_content,
                    "score": round(float(score), 4),
                    "metadata": metadata,
                    "chunk_id": metadata.get("chunk_id", ""),
                }
            )
        return records

    def _search_local(self, query: str, limit: int, use_embedding: bool = True) -> List[Dict[str, Any]]:
        if self._local is None:
            return []
        vector = None
        if use_embedding and self._probe_embedding():
            try:
                vector = self.embeddings.embed_query(query)
            except EmbeddingUnavailable:
                vector = None
        # 统一记录结构（与 Milvus 分支保持一致，避免上游取不到 snippet）
        records: List[Dict[str, Any]] = []
        for item in self._local.search(query, limit=limit, query_vector=vector):
            records.append(
                {
                    "doc_id": item.get("doc_id", ""),
                    "title": item.get("title", ""),
                    "source": item.get("source", ""),
                    "snippet": item.get("content", ""),
                    "score": item.get("score", 0.0),
                    "metadata": item.get("metadata", {}),
                    "chunk_id": item.get("chunk_id", ""),
                }
            )
        return records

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
        """写入已经切分好的分块；每项 {doc_id,title,source,content,metadata}。"""
        documents = [doc for doc in documents if str(doc.get("content") or "").strip()]
        if not documents:
            return {"documents": 0, "chunks": 0}
        vectors = self._embed([str(doc["content"]) for doc in documents])
        if self.backend == "milvus" and self._milvus is not None:
            try:
                from langchain_core.documents import Document

                payload = [
                    Document(
                        page_content=str(doc["content"]),
                        metadata={
                            "doc_id": doc.get("doc_id", ""),
                            "title": doc.get("title", ""),
                            "source": doc.get("source", ""),
                            **(doc.get("metadata") or {}),
                        },
                    )
                    for doc in documents
                ]
                self._milvus.add_documents(payload)
                return {
                    "documents": len({str(doc.get("doc_id", "")) for doc in documents}),
                    "chunks": len(payload),
                }
            except Exception as exc:  # noqa: BLE001
                logger.warning("Milvus 写入失败，转存本地向量库：%s", exc)
                if self._local is None:
                    self._local = LocalVectorStore(self.config.vector_dir / "rag.sqlite3")
        if self._local is None:
            self._local = LocalVectorStore(self.config.vector_dir / "rag.sqlite3")
        written = self._local.add_chunks(documents, vectors)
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
        """灌入 Markdown / 文本文件或目录。"""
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
        total_chunks = 0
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
            result = self.ingest_text(
                body,
                source=str(file),
                title=title,
                doc_id=doc_id,
                metadata={
                    key: value
                    for key, value in metadata.items()
                    if key not in {"title", "doc_id"}
                },
            )
            total_chunks += result["chunks"]
        return {
            "files": len(files),
            "documents": len(files) - len(skipped),
            "chunks": total_chunks,
            "skipped": skipped,
            "rebuild": rebuild,
        }

    def reset(self) -> int:
        removed = 0
        if self._local is not None:
            removed += self._local.reset()
        # 清空 embedding 客户端已学的维度，重建时可换成不同维度的模型
        if isinstance(self.embeddings, FallbackEmbeddingClient):
            self.embeddings.reset_dim()
        self._embedding_ok = None
        self._embedding_checked_at = 0.0
        if self.backend == "milvus" and self._milvus is not None:
            try:
                self._milvus.drop()  # type: ignore[union-attr]
            except Exception as exc:  # noqa: BLE001
                logger.warning("删除 Milvus collection 失败：%s", exc)
        return removed

    # ------------------------------------------------------------------ 统计
    def stats(self) -> Dict[str, Any]:
        info: Dict[str, Any] = {
            "backend": self.backend,
            "collection": self.config.rag_collection,
            "embedding_model": self.config.embedding_model,
            "embedding_base_url": self.embeddings.base_url,
            "embedding_fallback_base_url": getattr(self.embeddings, "fallback_base_url", ""),
            # 尚未探测过时，如实反映「是否配置了向量化」，而不是笼统报 false
            "embedding_ok": (
                bool(self._embedding_ok)
                if self._embedding_ok is not None
                else self.embeddings.configured
            ),
            "dim": self.embeddings.dim or 0,
            "documents": 0,
            "chunks": 0,
            "available": True,
            "last_error": self._last_error,
        }
        if self._local is not None:
            counts = self._local.count()
            info.update(
                {
                    "documents": counts["documents"],
                    "chunks": counts["chunks"],
                    "vectorized": counts["vectorized"],
                    "dim": counts["dim"] or info["dim"],
                }
            )
        return info

    def health(self) -> Dict[str, Any]:
        stats = self.stats()
        embedding = self.embeddings.health()
        return {
            "ok": True,
            "backend": stats["backend"],
            "chunks": stats["chunks"],
            "documents": stats["documents"],
            "embedding_ok": embedding["ok"],
            "embedding_model": stats["embedding_model"],
            "embedding_base_url": stats.get("embedding_base_url", ""),
            "embedding_fallback_base_url": stats.get("embedding_fallback_base_url", ""),
            "embedding_mode": embedding.get("mode", ""),
            "dim": embedding["dim"] or stats["dim"],
            "error": embedding["error"] or stats["last_error"],
        }


class _EmbeddingAdapter:
    """把 EmbeddingClient 适配成 LangChain Embeddings（Milvus 需要）。"""

    def __init__(self, client: EmbeddingClient) -> None:
        self._client = client

    def embed_documents(self, texts: List[str]) -> List[List[float]]:  # noqa: D102
        return self._client.embed_documents(texts)

    def embed_query(self, text: str) -> List[float]:  # noqa: D102
        return self._client.embed_query(text)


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
