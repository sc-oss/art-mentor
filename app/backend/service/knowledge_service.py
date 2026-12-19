"""知识库文档上传服务（管理端）。

职责：
  * 接收浏览器上传的 md/txt + 必填元数据，归一化成带 front-matter 的 md；
  * 把「切分 → 向量化 → 写入本地 SQLite + Qdrant」放到后台单线程队列，
    避免阻塞 HTTP 请求（bge-m3 在 CPU 上较慢）；
  * 维护内存任务状态，供管理页轮询；
  * 提供文档列表与删除（本地 chunks + Qdrant points + 上传文件）。

命名约定：
  * 每次上传都会生成新的 doc_id（同名文件永远是新版本，不覆盖旧文档）；
  * 归一化文档写到 data/uploads/corpus/<doc_id>.md，原文件写到 data/uploads/raw/<doc_id><ext>。
"""

from __future__ import annotations

import logging
import queue
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from ...agent.rag.core import parse_front_matter

logger = logging.getLogger("art_mentor.knowledge")

ROOT_DIR = Path(__file__).resolve().parents[3]
UPLOAD_ROOT = ROOT_DIR / "data" / "uploads"
RAW_DIR = UPLOAD_ROOT / "raw"
CORPUS_DIR = UPLOAD_ROOT / "corpus"

ALLOWED_EXTENSIONS = {".md", ".markdown", ".txt"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 纯文本 5MB 足够大
MAX_TITLE_LENGTH = 200

# 来源类型：只有 official 会触发「按年份过滤」的检索语义
SOURCE_TYPES = {"official", "policy", "material", "other"}
SOURCE_TYPE_LABELS = {
    "official": "官方数据",
    "policy": "政策文件",
    "material": "方法资料",
    "other": "其他",
}
# 文档类型
DOC_TYPES = {"policy", "method", "data", "guide", "material", "other"}
DOC_TYPE_CATEGORY = {
    "policy": "政策规则",
    "method": "方法攻略",
    "data": "数据参考",
    "guide": "流程指南",
    "material": "其他资料",
    "other": "其他资料",
}
RESERVED_METADATA_KEYS = {
    "doc_id",
    "title",
    "category",
    "province",
    "year",
    "batch",
    "art_category",
    "doc_type",
    "source_type",
    "original_filename",
    "uploaded_at",
    "chunk_index",
    "chunk_total",
}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _clean_text(value: Any, *, field: str, max_length: int = 120) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    if not text:
        raise ValueError(f"{field} 不能为空")
    if len(text) > max_length:
        raise ValueError(f"{field} 长度不能超过 {max_length} 个字符")
    return text


def _format_front_matter_value(value: Any) -> str:
    if isinstance(value, (list, tuple, set)):
        return ",".join(str(item) for item in value)
    return str(value).replace("\r", " ").replace("\n", " ").strip()


class KnowledgeService:
    """上传灌库 + 任务 + 文档管理（进程级单例）。"""

    def __init__(self) -> None:
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._job_order: List[str] = []
        self._lock = threading.Lock()
        self._queue: "queue.Queue[str]" = queue.Queue()
        self._worker: Optional[threading.Thread] = None
        self._ensure_worker()

    # ------------------------------------------------------------------ 运行时
    @staticmethod
    def _runtime():
        from .chat_service import get_chat_service

        return get_chat_service().runtime

    # ------------------------------------------------------------------ 任务线程
    def _ensure_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(
            target=self._worker_loop, daemon=True, name="kb-upload-worker"
        )
        self._worker.start()

    def _worker_loop(self) -> None:
        while True:
            job_id = self._queue.get()
            try:
                self._run_job(job_id)
            except Exception:  # noqa: BLE001
                logger.exception("上传灌库任务异常 job=%s", job_id)
            finally:
                self._queue.task_done()

    def _run_job(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            path = job.get("_normalized_path", "")
            doc_id = job.get("doc_id", "")
            self._update_locked(
                job, status="running", stage="向量化入库中", progress=10, started_at=_now()
            )
        logger.info("开始上传灌库 job=%s doc_id=%s", job_id, doc_id)
        runtime = None
        try:
            runtime = self._runtime()
            result = runtime.ingest([path], rebuild=False)
            chunks = int(result.get("chunks") or 0)
            if chunks <= 0:
                raise RuntimeError("未切分出有效文本（文件可能为空）")
            warning = ""
            try:
                rag = runtime.rag
                if rag is not None and not rag.stats().get("embedding_ok", True):
                    warning = "embedding 不可用，已仅写入关键词索引（BM25）"
            except Exception:  # noqa: BLE001
                pass
            message = f"已入库 {chunks} 个分块"
            if warning:
                message += f"（{warning}）"
            with self._lock:
                job = self._jobs.get(job_id)
                if job is not None:
                    self._update_locked(
                        job,
                        status="done",
                        stage="完成",
                        progress=100,
                        chunks=chunks,
                        warning=warning,
                        message=message,
                        finished_at=_now(),
                    )
            logger.info("上传灌库完成 job=%s doc_id=%s chunks=%s", job_id, doc_id, chunks)
        except Exception as exc:  # noqa: BLE001
            logger.exception("上传灌库失败 job=%s doc_id=%s", job_id, doc_id)
            # 尽量清理半成品，避免出现「任务失败但库里有残块」
            try:
                if runtime is not None and runtime.rag is not None:
                    runtime.rag.delete_document(doc_id)
            except Exception:  # noqa: BLE001
                logger.warning("清理失败文档 %s 时出错", doc_id, exc_info=True)
            self._remove_upload_files(doc_id)
            with self._lock:
                job = self._jobs.get(job_id)
                if job is not None:
                    self._update_locked(
                        job,
                        status="failed",
                        stage="失败",
                        progress=100,
                        message="入库失败",
                        error=f"{type(exc).__name__}: {exc}",
                        finished_at=_now(),
                    )

    @staticmethod
    def _update_locked(job: Dict[str, Any], **updates: Any) -> None:
        job.update(updates)

    # ------------------------------------------------------------------ 上传
    def submit_upload(
        self,
        *,
        filename: str,
        content: bytes,
        title: str,
        source_type: str,
        year: int,
        province: str,
        art_category: str,
        batch: str,
        doc_type: str,
    ) -> Dict[str, Any]:
        """校验 + 落盘归一化 md + 创建任务；返回任务（公开字段）。"""
        original_name = Path(str(filename or "upload").replace("\\", "/")).name
        extension = Path(original_name).suffix.lower()
        if extension not in ALLOWED_EXTENSIONS:
            raise ValueError("仅支持 .md / .markdown / .txt 文件")
        if not content:
            raise ValueError("文件内容为空")
        if len(content) > MAX_UPLOAD_BYTES:
            raise ValueError(f"文件过大（上限 {MAX_UPLOAD_BYTES // 1024 // 1024}MB）")
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError("文件必须是 UTF-8 编码的文本") from exc

        title = _clean_text(title, field="标题", max_length=MAX_TITLE_LENGTH)
        source_type = str(source_type or "").strip().lower()
        if source_type not in SOURCE_TYPES:
            raise ValueError(f"来源类型必须是 {sorted(SOURCE_TYPES)} 之一")
        try:
            year_value = int(year)
        except (TypeError, ValueError) as exc:
            raise ValueError("年份必须是整数") from exc
        if not 2000 <= year_value <= 2100:
            raise ValueError("年份必须在 2000~2100 之间")
        province = _clean_text(province, field="省份", max_length=30)
        art_category = _clean_text(art_category, field="科类", max_length=40)
        batch = _clean_text(batch, field="批次", max_length=40)
        doc_type = str(doc_type or "").strip().lower()
        if doc_type not in DOC_TYPES:
            raise ValueError(f"文档类型必须是 {sorted(DOC_TYPES)} 之一")

        doc_id = f"upload-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}"
        uploaded_at = _now()
        category = DOC_TYPE_CATEGORY.get(doc_type, "其他资料")

        # md 文件保留原有 front-matter 里的额外字段（tags 等），主元数据以表单为准
        front_matter: Dict[str, Any] = {}
        body = text
        if extension in {".md", ".markdown"}:
            front_matter, body = parse_front_matter(text)
        extras = {
            key: value
            for key, value in front_matter.items()
            if key not in RESERVED_METADATA_KEYS and str(value).strip() != ""
        }
        body = body.strip()
        if not body:
            raise ValueError("文件正文为空")
        if not body.lstrip().startswith("#"):
            body = f"# {title}\n\n{body}"

        metadata: Dict[str, Any] = {
            "doc_id": doc_id,
            "title": title,
            "category": category,
            "province": province,
            "year": year_value,
            "batch": batch,
            "art_category": art_category,
            "doc_type": doc_type,
            "source_type": source_type,
            "original_filename": original_name,
            "uploaded_at": uploaded_at,
            **extras,
        }
        header = ["---"] + [
            f"{key}: {_format_front_matter_value(value)}" for key, value in metadata.items()
        ] + ["---"]
        normalized = "\n".join(header) + "\n\n" + body + "\n"

        RAW_DIR.mkdir(parents=True, exist_ok=True)
        CORPUS_DIR.mkdir(parents=True, exist_ok=True)
        raw_path = RAW_DIR / f"{doc_id}{extension}"
        normalized_path = CORPUS_DIR / f"{doc_id}.md"
        raw_path.write_bytes(content)
        normalized_path.write_text(normalized, encoding="utf-8")

        job_id = f"job-{uuid.uuid4().hex[:12]}"
        public_metadata = {
            key: value
            for key, value in metadata.items()
            if key in {"doc_id", "title", "province", "year", "batch", "art_category", "doc_type", "source_type", "category", "original_filename"}
        }
        job: Dict[str, Any] = {
            "job_id": job_id,
            "status": "queued",
            "stage": "排队中",
            "progress": 0,
            "message": "已接收，等待后台灌库",
            "doc_id": doc_id,
            "file_name": original_name,
            "title": title,
            "chunks": 0,
            "error": "",
            "warning": "",
            "created_at": _now(),
            "started_at": "",
            "finished_at": "",
            "metadata": public_metadata,
            "_normalized_path": str(normalized_path),
            "_raw_extension": extension,
        }
        with self._lock:
            self._jobs[job_id] = job
            self._job_order.append(job_id)
            self._prune_locked()
            public = dict(job)
        self._queue.put(job_id)
        logger.info("已接收上传：%s -> doc_id=%s job=%s", original_name, doc_id, job_id)
        return self._public_job(public)

    # ------------------------------------------------------------------ 任务查询
    def list_jobs(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            ids = list(reversed(self._job_order))[: max(1, int(limit))]
            jobs = [self._public_job(dict(self._jobs[job_id])) for job_id in ids if job_id in self._jobs]
        return jobs

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            return self._public_job(dict(job)) if job else None

    # ------------------------------------------------------------------ 文档管理
    def documents(self) -> List[Dict[str, Any]]:
        runtime = self._runtime()
        if runtime.rag is None:
            return []
        return runtime.rag.list_documents()

    def delete_document(self, doc_id: str) -> Dict[str, Any]:
        doc_id = str(doc_id or "").strip()
        if not doc_id:
            raise ValueError("doc_id 不能为空")
        runtime = self._runtime()
        if runtime.rag is None:
            return {"found": False, "doc_id": doc_id, "chunks": 0, "qdrant_deleted": False}
        result = runtime.rag.delete_document(doc_id)
        if not result.get("found") or result.get("error"):
            return result
        result["files_deleted"] = self._remove_upload_files(doc_id)
        try:
            from ...agent.tools import clear_search_cache

            clear_search_cache()
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理检索缓存失败：%s", exc)
        return result

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _public_job(job: Dict[str, Any]) -> Dict[str, Any]:
        return {key: value for key, value in job.items() if not key.startswith("_")}

    def _prune_locked(self, keep: int = 200) -> None:
        """只保留最近 keep 条任务（优先清理已结束的旧任务）。"""
        if len(self._job_order) <= keep:
            return
        removable = [
            job_id
            for job_id in self._job_order
            if self._jobs.get(job_id, {}).get("status") in {"done", "failed"}
        ]
        while len(self._job_order) > keep and removable:
            job_id = removable.pop(0)
            self._job_order.remove(job_id)
            self._jobs.pop(job_id, None)

    def _remove_upload_files(self, doc_id: str) -> List[str]:
        """只删除 data/uploads 下与该 doc_id 对应的文件（防御路径穿越）。"""
        removed: List[str] = []
        for path in (RAW_DIR.glob(f"{doc_id}.*"), CORPUS_DIR.glob(f"{doc_id}.md")):
            for item in path:
                try:
                    item.unlink()
                    removed.append(str(item))
                except OSError:
                    logger.warning("删除上传文件失败：%s", item, exc_info=True)
        return removed


_KNOWLEDGE_SERVICE: Optional[KnowledgeService] = None
_KNOWLEDGE_LOCK = threading.Lock()


def get_knowledge_service() -> KnowledgeService:
    """进程级单例。"""
    global _KNOWLEDGE_SERVICE
    with _KNOWLEDGE_LOCK:
        if _KNOWLEDGE_SERVICE is None:
            _KNOWLEDGE_SERVICE = KnowledgeService()
        return _KNOWLEDGE_SERVICE


__all__ = [
    "KnowledgeService",
    "get_knowledge_service",
    "ALLOWED_EXTENSIONS",
    "MAX_UPLOAD_BYTES",
    "SOURCE_TYPES",
    "DOC_TYPES",
    "SOURCE_TYPE_LABELS",
    "DOC_TYPE_CATEGORY",
]
