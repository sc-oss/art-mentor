"""本地向量库（SQLite + NumPy）。

定位：当没有 Milvus 时，作为**功能等价**的本地 RAG 存储：
  * 分块文本与元数据持久化在 SQLite；
  * 向量以 float32 二进制存 BLOB，检索时载入 NumPy 矩阵做余弦相似度；
  * 有向量就用向量召回，没有向量（无 API Key / 离线）自动退化为
    中文字符二元组 + 关键词的打分检索，保证系统永远「有答案可给」。

适用规模：数千到数万条分块（本项目的种子语料只有几百条，绰绰有余）。
更大规模请通过 `ENABLE_MILVUS=true` + `MILVUS_HOST` 切到 Milvus。
"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

logger = logging.getLogger("art_mentor.rag.local_store")

_ASCII_WORD_RE = re.compile(r"[a-zA-Z0-9_]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def tokenize(text: str) -> List[str]:
    """极简中文分词：CJK 字符二元组 + 英文/数字词。"""
    text = (text or "").lower()
    tokens: List[str] = [word for word in _ASCII_WORD_RE.findall(text)]
    cjk = _CJK_RE.findall(text)
    tokens.extend("".join(pair) for pair in zip(cjk, cjk[1:]))
    tokens.extend(cjk)
    return tokens


def keyword_score(query: str, text: str) -> float:
    """关键词相关性打分（0-1）：二元组重叠 + 完整子串加成。"""
    query_tokens = set(tokenize(query))
    if not query_tokens:
        return 0.0
    text_tokens = tokenize(text)
    if not text_tokens:
        return 0.0
    text_set = set(text_tokens)
    overlap = len(query_tokens & text_set) / len(query_tokens)
    # 二元组命中权重更高
    bigrams = {token for token in query_tokens if len(token) == 2}
    bigram_hits = len(bigrams & text_set) / len(bigrams) if bigrams else 0.0
    bonus = 0.25 if query and query in text else 0.0
    return min(1.0, 0.45 * overlap + 0.45 * bigram_hits + bonus)


class LocalVectorStore:
    """SQLite 持久化的本地向量库。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._matrix: Optional[np.ndarray] = None
        self._matrix_ids: List[str] = []
        self._chunk_cache: Dict[str, Dict[str, Any]] = {}
        self._version: int = 0  # 每次写入/删除自增，用于上层缓存（BM25 索引）失效
        self._init_schema()

    # ------------------------------------------------------------------ 基础
    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path), timeout=15)
        connection.row_factory = sqlite3.Row
        return connection

    def _init_schema(self) -> None:
        with self._lock, self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS rag_chunks (
                    id          TEXT PRIMARY KEY,
                    doc_id      TEXT NOT NULL,
                    title       TEXT,
                    source      TEXT,
                    content     TEXT NOT NULL,
                    embedding   BLOB,
                    dim         INTEGER DEFAULT 0,
                    metadata    TEXT,
                    created_at  TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_rag_chunks_doc ON rag_chunks(doc_id);
                CREATE INDEX IF NOT EXISTS idx_rag_chunks_source ON rag_chunks(source);
                CREATE TABLE IF NOT EXISTS rag_meta (
                    k TEXT PRIMARY KEY,
                    v TEXT
                );
                """
            )

    # ------------------------------------------------------------------ 元数据
    def set_meta(self, key: str, value: str) -> None:
        """写入库级元数据（例如生成向量所用的 embedding 模型）。"""
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO rag_meta (k, v) VALUES (?, ?) "
                "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (str(key), str(value)),
            )

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT v FROM rag_meta WHERE k = ?", (str(key),)).fetchone()
        return str(row[0]) if row and row[0] is not None else default

    # ------------------------------------------------------------------ 写入
    def add_chunks(
        self,
        chunks: Sequence[Dict[str, Any]],
        embeddings: Optional[Sequence[Sequence[float]]] = None,
    ) -> int:
        """写入分块。chunks 每项：{doc_id,title,source,content,metadata}。"""
        if not chunks:
            return 0
        rows = []
        for index, chunk in enumerate(chunks):
            vector = None
            dim = 0
            if embeddings is not None and index < len(embeddings) and embeddings[index]:
                vector = np.asarray(embeddings[index], dtype=np.float32).tobytes()
                dim = len(embeddings[index])
            rows.append(
                (
                    str(chunk.get("chunk_id") or uuid.uuid4()),
                    str(chunk.get("doc_id") or ""),
                    str(chunk.get("title") or ""),
                    str(chunk.get("source") or ""),
                    str(chunk.get("content") or ""),
                    vector,
                    dim,
                    json.dumps(chunk.get("metadata") or {}, ensure_ascii=False),
                    _now(),
                )
            )
        with self._lock, self._connect() as connection:
            connection.executemany(
                """INSERT INTO rag_chunks
                   (id, doc_id, title, source, content, embedding, dim, metadata, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
        self._matrix = None
        self._version += 1
        logger.info("本地向量库写入 %s 个分块（含向量 %s 条）", len(rows), sum(1 for r in rows if r[5]))
        return len(rows)

    def delete_by_source(self, source: str) -> int:
        with self._lock, self._connect() as connection:
            cursor = connection.execute("DELETE FROM rag_chunks WHERE source = ?", (source,))
            deleted = cursor.rowcount or 0
        self._matrix = None
        self._version += 1
        return deleted

    def delete_by_doc_id(self, doc_id: str) -> int:
        """删除某个文档的全部分块。"""
        with self._lock, self._connect() as connection:
            cursor = connection.execute("DELETE FROM rag_chunks WHERE doc_id = ?", (str(doc_id),))
            deleted = cursor.rowcount or 0
        self._matrix = None
        self._version += 1
        return deleted

    def get_document(self, doc_id: str) -> Optional[Dict[str, Any]]:
        """按 doc_id 取单个文档的聚合信息；不存在返回 None。"""
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT doc_id, title, source, metadata, created_at, "
                "(embedding IS NOT NULL) AS vectorized FROM rag_chunks WHERE doc_id = ?",
                (str(doc_id),),
            ).fetchall()
        if not rows:
            return None
        metadata: Dict[str, Any] = {}
        for row in rows:
            try:
                metadata = json.loads(row["metadata"] or "{}")
                break
            except (TypeError, ValueError):
                continue
        return {
            "doc_id": str(rows[0]["doc_id"] or ""),
            "title": str(rows[0]["title"] or ""),
            "source": str(rows[0]["source"] or ""),
            "chunks": len(rows),
            "vectorized": sum(1 for row in rows if row["vectorized"]),
            "created_at": min(str(row["created_at"] or "") for row in rows),
            "metadata": metadata if isinstance(metadata, dict) else {},
        }

    def list_documents(self) -> List[Dict[str, Any]]:
        """按 doc_id 聚合文档列表（标题/来源/分块数/向量化数/时间/元数据）。"""
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT doc_id, title, source, metadata, created_at, "
                "(embedding IS NOT NULL) AS vectorized FROM rag_chunks ORDER BY created_at DESC"
            ).fetchall()
        documents: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            doc_id = str(row["doc_id"] or "")
            document = documents.get(doc_id)
            if document is None:
                try:
                    metadata = json.loads(row["metadata"] or "{}")
                except (TypeError, ValueError):
                    metadata = {}
                document = {
                    "doc_id": doc_id,
                    "title": str(row["title"] or ""),
                    "source": str(row["source"] or ""),
                    "chunks": 0,
                    "vectorized": 0,
                    "created_at": str(row["created_at"] or ""),
                    "metadata": metadata if isinstance(metadata, dict) else {},
                }
                documents[doc_id] = document
            document["chunks"] += 1
            if row["vectorized"]:
                document["vectorized"] += 1
            created_at = str(row["created_at"] or "")
            if created_at and (not document["created_at"] or created_at < document["created_at"]):
                document["created_at"] = created_at
        return sorted(documents.values(), key=lambda item: item["created_at"], reverse=True)

    def reset(self) -> int:
        with self._lock, self._connect() as connection:
            cursor = connection.execute("DELETE FROM rag_chunks")
            deleted = cursor.rowcount or 0
            connection.execute("DELETE FROM rag_meta")
        self._matrix = None
        self._chunk_cache.clear()
        self._version += 1
        return deleted

    @property
    def version(self) -> int:
        """数据版本号：写入/删除/重置后自增，供上层判断缓存是否失效。"""
        return self._version

    def get_vectors(self) -> Dict[str, List[float]]:
        """返回 chunk_id -> 归一化向量 的映射（供重建外部向量库，不重新做 embedding）。"""
        matrix, ids = self._load_matrix()
        if matrix is None or not ids:
            return {}
        return {chunk_id: row.tolist() for chunk_id, row in zip(ids, matrix)}

    def list_chunks(self) -> List[Dict[str, Any]]:
        """返回全部分块（文本 + 元数据，不含向量），供 BM25 等关键词检索使用。"""
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT id, doc_id, title, source, content, metadata FROM rag_chunks"
            ).fetchall()
        chunks: List[Dict[str, Any]] = []
        for row in rows:
            try:
                metadata = json.loads(row["metadata"] or "{}")
            except (TypeError, ValueError):
                metadata = {}
            chunks.append(
                {
                    "chunk_id": str(row["id"]),
                    "doc_id": str(row["doc_id"] or ""),
                    "title": str(row["title"] or ""),
                    "source": str(row["source"] or ""),
                    "content": str(row["content"] or ""),
                    "metadata": metadata if isinstance(metadata, dict) else {},
                }
            )
        return chunks

    # ------------------------------------------------------------------ 统计
    def count(self) -> Dict[str, int]:
        with self._lock, self._connect() as connection:
            chunks = connection.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0]
            documents = connection.execute(
                "SELECT COUNT(DISTINCT doc_id) FROM rag_chunks"
            ).fetchone()[0]
            vectorized = connection.execute(
                "SELECT COUNT(*) FROM rag_chunks WHERE embedding IS NOT NULL"
            ).fetchone()[0]
            dim_row = connection.execute(
                "SELECT dim FROM rag_chunks WHERE dim > 0 LIMIT 1"
            ).fetchone()
        return {
            "chunks": int(chunks),
            "documents": int(documents),
            "vectorized": int(vectorized),
            "dim": int(dim_row[0]) if dim_row else 0,
        }

    def list_sources(self) -> List[str]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT DISTINCT source FROM rag_chunks ORDER BY source"
            ).fetchall()
        return [str(row[0]) for row in rows if row[0]]

    # ------------------------------------------------------------------ 检索
    def _load_matrix(self) -> Tuple[Optional[np.ndarray], List[str]]:
        if self._matrix is not None:
            return self._matrix, self._matrix_ids
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT id, embedding, dim FROM rag_chunks WHERE embedding IS NOT NULL"
            ).fetchall()
        vectors: List[np.ndarray] = []
        ids: List[str] = []
        for row in rows:
            if not row["embedding"]:
                continue
            vector = np.frombuffer(row["embedding"], dtype=np.float32)
            if vector.size == 0:
                continue
            vectors.append(vector)
            ids.append(str(row["id"]))
        if vectors:
            # 防御：维度不一致（换过 embedding 模型但未重建）时只保留同维度的向量
            first_dim = vectors[0].shape[0]
            kept = [(v, i) for v, i in zip(vectors, ids) if v.shape[0] == first_dim]
            if len(kept) != len(vectors):
                logger.warning(
                    "向量维度不一致：保留 %s/%s 条 %s 维向量（其余维度已忽略，建议重建向量库）",
                    len(kept), len(vectors), first_dim,
                )
            matrix = np.vstack([v for v, _ in kept])
            ids = [i for _, i in kept]
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            matrix = matrix / norms
        else:
            matrix = None
        self._matrix, self._matrix_ids = matrix, ids
        return matrix, ids

    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        query_vector: Optional[Sequence[float]] = None,
        doc_ids: Optional[Iterable[str]] = None,
    ) -> List[Dict[str, Any]]:
        """混合检索：有查询向量时用余弦相似度，否则退化为关键词打分。"""
        started = time.perf_counter()
        doc_filter = set(doc_ids) if doc_ids else None
        results: List[Dict[str, Any]] = []

        scores: Dict[str, float] = {}
        if query_vector:
            matrix, ids = self._load_matrix()
            if matrix is not None and ids:
                vector = np.asarray(query_vector, dtype=np.float32)
                norm = float(np.linalg.norm(vector)) or 1.0
                similarity = matrix @ (vector / norm)
                for chunk_id, score in zip(ids, similarity.tolist()):
                    scores[chunk_id] = float(score)

        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT id, doc_id, title, source, content, metadata FROM rag_chunks"
            ).fetchall()

        for row in rows:
            if doc_filter and str(row["doc_id"]) not in doc_filter:
                continue
            chunk_id = str(row["id"])
            text = f"{row['title'] or ''} {row['content'] or ''}"
            if chunk_id in scores:
                score = 0.75 * scores[chunk_id] + 0.25 * keyword_score(query, text)
                mode = "vector+keyword"
            else:
                score = keyword_score(query, text)
                mode = "keyword"
            if score <= 0:
                continue
            results.append(
                {
                    "chunk_id": chunk_id,
                    "doc_id": str(row["doc_id"] or ""),
                    "title": str(row["title"] or ""),
                    "source": str(row["source"] or ""),
                    "content": str(row["content"] or ""),
                    "metadata": json.loads(row["metadata"] or "{}"),
                    "score": round(float(score), 4),
                    "mode": mode,
                }
            )

        results.sort(key=lambda item: item["score"], reverse=True)
        top = results[: max(1, limit)]
        logger.debug(
            "本地检索 query=%r 命中=%s 耗时=%.3fs", query[:30], len(top), time.perf_counter() - started
        )
        return top

    def search_vector(
        self,
        query_vector: Sequence[float],
        *,
        limit: int = 5,
    ) -> List[Dict[str, Any]]:
        """纯向量检索（余弦相似度），供 LlamaIndex 混合检索的向量路使用。

        与 `search()` 的区别：不做关键词加权混合，分数就是余弦相似度。
        """
        if not query_vector:
            return []
        matrix, ids = self._load_matrix()
        if matrix is None or not ids:
            return []
        vector = np.asarray(query_vector, dtype=np.float32)
        if vector.shape[0] != matrix.shape[1]:
            logger.warning(
                "查询向量维度 %s 与库里 %s 不一致，向量检索跳过", vector.shape[0], matrix.shape[1]
            )
            return []
        norm = float(np.linalg.norm(vector)) or 1.0
        similarity = matrix @ (vector / norm)
        score_by_id = {chunk_id: float(score) for chunk_id, score in zip(ids, similarity.tolist())}
        if not score_by_id:
            return []

        with self._lock, self._connect() as connection:
            placeholders = ",".join("?" for _ in score_by_id)
            rows = connection.execute(
                "SELECT id, doc_id, title, source, content, metadata FROM rag_chunks "
                f"WHERE id IN ({placeholders})",
                list(score_by_id.keys()),
            ).fetchall()

        results: List[Dict[str, Any]] = []
        for row in rows:
            try:
                metadata = json.loads(row["metadata"] or "{}")
            except (TypeError, ValueError):
                metadata = {}
            results.append(
                {
                    "chunk_id": str(row["id"]),
                    "doc_id": str(row["doc_id"] or ""),
                    "title": str(row["title"] or ""),
                    "source": str(row["source"] or ""),
                    "content": str(row["content"] or ""),
                    "metadata": metadata if isinstance(metadata, dict) else {},
                    "score": round(score_by_id[str(row["id"])], 4),
                    "mode": "vector",
                }
            )
        results.sort(key=lambda item: item["score"], reverse=True)
        return results[: max(1, limit)]


__all__ = ["LocalVectorStore", "keyword_score", "tokenize"]
