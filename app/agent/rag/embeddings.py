"""向量化客户端。

默认使用阿里云百炼（DashScope）的兼容模式接口：
    POST https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings
    {"model": "text-embedding-v1", "input": ["文本1", "文本2"]}
`text-embedding-v1` 输出 1536 维向量。

设计取舍：
  * 不依赖 langchain_community 的 DashScopeEmbeddings，直接走 HTTP，
    这样可以精确控制批大小、超时、错误重试，并拿到确定的向量维度；
  * 无 Key / 网络不可用时抛 `EmbeddingUnavailable`，由 RAG 层切换到关键词检索，
    而不是用伪造的向量硬撑——伪向量会让相似度检索给出看似合理但错误的排序。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Sequence

import httpx

logger = logging.getLogger("art_mentor.rag.embeddings")

DASHSCOPE_EMBED_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings"
DEFAULT_BATCH_SIZE = 10


def normalize_embedding_url(base_url: str) -> str:
    """把用户填的基址规范成完整的 /v1/embeddings 端点。

    支持三种写法：
      * 留空                     → DashScope 默认地址
      * http://host:port         → http://host:port/v1/embeddings
      * http://host:port/v1      → http://host:port/v1/embeddings
      * http://host:port/v1/embeddings → 原样使用
    """
    url = (base_url or "").strip().rstrip("/")
    if not url:
        return DASHSCOPE_EMBED_URL
    if url.endswith("/embeddings"):
        return url
    if url.endswith("/v1"):
        return f"{url}/embeddings"
    return f"{url}/v1/embeddings"


class EmbeddingUnavailable(RuntimeError):
    """向量化服务不可用（缺少 Key、网络错误、限流等）。"""


class EmbeddingClient:
    """DashScope 文本向量化客户端（带进程内缓存）。"""

    def __init__(
        self,
        api_key: str,
        model: str = "text-embedding-v1",
        *,
        timeout: float = 30.0,
        batch_size: int = DEFAULT_BATCH_SIZE,
        base_url: str = DASHSCOPE_EMBED_URL,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.model = model
        self.timeout = timeout
        self.batch_size = max(1, batch_size)
        self.base_url = normalize_embedding_url(base_url)
        self._dim: Optional[int] = None
        self._cache: Dict[str, List[float]] = {}
        self._last_error: str = ""

    # ------------------------------------------------------------------ 属性
    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    @property
    def dim(self) -> Optional[int]:
        return self._dim

    @property
    def last_error(self) -> str:
        return self._last_error

    # ------------------------------------------------------------------ 对外
    def embed_documents(self, texts: Sequence[str]) -> List[List[float]]:
        """批量向量化；失败抛 EmbeddingUnavailable。"""
        texts = [str(text or "") for text in texts]
        if not texts:
            return []
        if not self.configured:
            raise EmbeddingUnavailable("未配置 DASHSCOPE_API_KEY，无法调用向量化服务")

        results: List[Optional[List[float]]] = [None] * len(texts)
        pending: List[tuple[int, str]] = []
        for index, text in enumerate(texts):
            cached = self._cache.get(text)
            if cached is not None:
                results[index] = cached
            else:
                pending.append((index, text))

        for start in range(0, len(pending), self.batch_size):
            batch = pending[start : start + self.batch_size]
            vectors = self._request([text for _, text in batch])
            for (index, text), vector in zip(batch, vectors):
                results[index] = vector
                self._cache[text] = vector

        return [vector or [] for vector in results]

    def embed_query(self, text: str) -> List[float]:
        vectors = self.embed_documents([text])
        return vectors[0] if vectors else []

    # ------------------------------------------------------------------ 内部
    def _request(self, texts: List[str]) -> List[List[float]]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload: Dict[str, Any] = {"model": self.model, "input": texts}
        started = time.perf_counter()
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.post(self.base_url, headers=headers, json=payload)
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"{type(exc).__name__}: {exc}"
            raise EmbeddingUnavailable(f"向量化请求失败：{self._last_error}") from exc

        if response.status_code != 200:
            self._last_error = f"HTTP {response.status_code}: {response.text[:200]}"
            raise EmbeddingUnavailable(f"向量化服务返回异常：{self._last_error}")

        try:
            payload_json = response.json()
            items = payload_json["data"]
            # 兼容模式返回顺序与入参一致；仍按 index 字段兜底排序
            items = sorted(items, key=lambda item: item.get("index", 0))
            vectors = [list(map(float, item["embedding"])) for item in items]
        except (KeyError, TypeError, ValueError) as exc:
            self._last_error = f"响应解析失败: {exc}"
            raise EmbeddingUnavailable(f"向量化响应解析失败：{self._last_error}") from exc

        if len(vectors) != len(texts):
            raise EmbeddingUnavailable(
                f"向量化返回条数不匹配：期望 {len(texts)}，实际 {len(vectors)}"
            )
        self._dim = len(vectors[0])
        logger.debug(
            "向量化完成 batch=%s dim=%s 耗时=%.2fs",
            len(texts),
            self._dim,
            time.perf_counter() - started,
        )
        return vectors

    def health(self) -> Dict[str, Any]:
        """轻量健康检查（真实调用一次，用于 /health 与 /knowledge/stats）。"""
        if not self.configured:
            return {"ok": False, "model": self.model, "dim": self._dim, "error": "未配置 API Key"}
        try:
            vector = self.embed_query("健康检查")
            return {"ok": bool(vector), "model": self.model, "dim": len(vector), "error": ""}
        except EmbeddingUnavailable as exc:
            return {"ok": False, "model": self.model, "dim": self._dim, "error": str(exc)}


__all__ = ["EmbeddingClient", "EmbeddingUnavailable", "DASHSCOPE_EMBED_URL", "normalize_embedding_url"]
