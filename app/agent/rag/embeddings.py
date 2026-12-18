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

import ipaddress
import logging
import threading
import time
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlparse

import httpx

logger = logging.getLogger("art_mentor.rag.embeddings")

DASHSCOPE_EMBED_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings"
DEFAULT_BATCH_SIZE = 10


def _bypass_proxy_for(base_url: str) -> bool:
    """内网/本机地址的请求应绕过 HTTP(S)_PROXY 代理，否则会绕一圈变慢。"""
    host = ""
    try:
        host = (urlparse(base_url).hostname or "").lower()
    except ValueError:
        return False
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        return False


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
        dimensions: Optional[int] = None,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.model = model
        self.timeout = timeout
        self.batch_size = max(1, batch_size)
        self.base_url = normalize_embedding_url(base_url)
        self.dimensions = int(dimensions) if dimensions else None
        # 本机/内网地址不走 HTTP 代理；公网地址（如 DashScope）仍可走代理
        self._trust_env = not _bypass_proxy_for(self.base_url)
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
        if self.dimensions:
            payload["dimensions"] = self.dimensions
        started = time.perf_counter()
        try:
            with httpx.Client(timeout=self.timeout, trust_env=self._trust_env) as client:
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


class FallbackEmbeddingClient:
    """主备 embedding 客户端：主服务失败（超时/网络错误）时回退到备用服务。

    要求主备模型输出维度一致，否则向量无法在同一向量库里比较。
    通过 `expected_dim` 与运行时校验保证：维度不一致会抛 `EmbeddingUnavailable`，
    由上层 RAGSystem 降级为关键词检索。

    主服务失败后会在 `primary_down_seconds` 内跳过主服务、直接用备用服务，
    避免每次都等待主服务超时。
    """

    def __init__(
        self,
        primary: EmbeddingClient,
        fallback: Optional[EmbeddingClient] = None,
        *,
        expected_dim: Optional[int] = None,
        primary_down_seconds: float = 120.0,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.expected_dim = int(expected_dim) if expected_dim else None
        self.primary_down_seconds = float(primary_down_seconds)
        self._primary_down_until = 0.0
        self._dim: Optional[int] = None
        self._last_error = ""
        self._mode = "primary"
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ 属性
    @property
    def base_url(self) -> str:
        return self.primary.base_url

    @property
    def fallback_base_url(self) -> str:
        return self.fallback.base_url if self.fallback is not None else ""

    @property
    def configured(self) -> bool:
        return bool(self.primary.configured or (self.fallback and self.fallback.configured))

    @property
    def dim(self) -> Optional[int]:
        return self._dim or self.primary.dim or (self.fallback.dim if self.fallback else None)

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def last_mode(self) -> str:
        """最近一次成功调用使用的是主服务还是备用服务：primary / fallback。"""
        return self._mode

    @property
    def last_model(self) -> str:
        """最近一次成功调用实际使用的 embedding 模型名。"""
        if self._mode == "fallback" and self.fallback is not None:
            return self.fallback.model
        return self.primary.model

    # ------------------------------------------------------------------ 内部
    def _validate(self, vector: Sequence[float]) -> List[float]:
        if not vector:
            raise EmbeddingUnavailable("向量化返回空向量")
        n = len(vector)
        if self.expected_dim and n != self.expected_dim:
            raise EmbeddingUnavailable(
                f"向量维度不一致：知识库期望 {self.expected_dim} 维，服务返回 {n} 维"
                "（换了模型需要重建向量库）"
            )
        if self._dim is None:
            self._dim = n
        elif n != self._dim:
            raise EmbeddingUnavailable(
                f"向量维度不一致：首次 {self._dim} 维，本次 {n} 维"
            )
        return list(vector)

    def _can_try_primary(self) -> bool:
        if self.fallback is None or not self.fallback.configured:
            return True
        return time.time() >= self._primary_down_until

    def _mark_primary_down(self) -> None:
        if self.fallback is not None and self.fallback.configured:
            self._primary_down_until = time.time() + self.primary_down_seconds

    def reset_dim(self) -> None:
        """清空已记录的维度与期望维度（重建向量库、更换模型时调用）。"""
        with self._lock:
            self._dim = None
            self.expected_dim = None

    # ------------------------------------------------------------------ 对外
    def embed_query(self, text: str) -> List[float]:
        errors: List[str] = []
        if self._can_try_primary():
            try:
                vector = self._validate(self.primary.embed_query(text))
                self._mode = "primary"
                self._last_error = ""
                return vector
            except EmbeddingUnavailable as exc:
                errors.append(f"primary: {exc}")
                self._mark_primary_down()
        if self.fallback is not None and self.fallback.configured:
            try:
                vector = self._validate(self.fallback.embed_query(text))
                self._mode = "fallback"
                self._last_error = ""
                return vector
            except EmbeddingUnavailable as exc:
                errors.append(f"fallback: {exc}")
        self._last_error = "; ".join(errors) or "向量化不可用"
        raise EmbeddingUnavailable(self._last_error)

    def embed_documents(self, texts: Sequence[str]) -> List[List[float]]:
        texts = [str(t or "") for t in texts]
        if not texts:
            return []
        errors: List[str] = []
        if self._can_try_primary():
            try:
                vectors = [self._validate(v) for v in self.primary.embed_documents(texts)]
                self._mode = "primary"
                self._last_error = ""
                return vectors
            except EmbeddingUnavailable as exc:
                errors.append(f"primary: {exc}")
                self._mark_primary_down()
        if self.fallback is not None and self.fallback.configured:
            try:
                vectors = [self._validate(v) for v in self.fallback.embed_documents(texts)]
                self._mode = "fallback"
                self._last_error = ""
                return vectors
            except EmbeddingUnavailable as exc:
                errors.append(f"fallback: {exc}")
        self._last_error = "; ".join(errors) or "向量化不可用"
        raise EmbeddingUnavailable(self._last_error)

    def health(self) -> Dict[str, Any]:
        """健康检查：优先主服务，主服务不可用时试备用服务。"""
        candidates: List[tuple[str, EmbeddingClient]] = []
        if self.fallback is not None and self.fallback.configured and not self._can_try_primary():
            candidates = [("fallback", self.fallback), ("primary", self.primary)]
        else:
            candidates = [("primary", self.primary)]
            if self.fallback is not None and self.fallback.configured:
                candidates.append(("fallback", self.fallback))
        last: Dict[str, Any] = {"ok": False, "model": self.primary.model, "dim": self._dim, "error": "未配置"}
        for name, client in candidates:
            result = client.health()
            result["mode"] = name
            if result.get("ok"):
                return result
            last = result
        return last


__all__ = [
    "EmbeddingClient",
    "FallbackEmbeddingClient",
    "EmbeddingUnavailable",
    "DASHSCOPE_EMBED_URL",
    "normalize_embedding_url",
]
