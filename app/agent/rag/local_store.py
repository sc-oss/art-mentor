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
                """
            )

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
                    str(uuid.uuid4()),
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
        logger.info("本地向量库写入 %s 个分块（含向量 %s 条）", len(rows), sum(1 for r in rows if r[5]))
        return len(rows)

    def delete_by_source(self, source: str) -> int:
        with self._lock, self._connect() as connection:
            cursor = connection.execute("DELETE FROM rag_chunks WHERE source = ?", (source,))
            deleted = cursor.rowcount or 0
        self._matrix = None
        return deleted

    def reset(self) -> int:
        with self._lock, self._connect() as connection:
            cursor = connection.execute("DELETE FROM rag_chunks")
            deleted = cursor.rowcount or 0
        self._matrix = None
        self._chunk_cache.clear()
        return deleted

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
            matrix = np.vstack(vectors)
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


__all__ = ["LocalVectorStore", "keyword_score", "tokenize"]
