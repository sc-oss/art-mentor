"""轻量鉴权：设备匿名身份 + 管理端账号密码会话。

设计目标（MVP）：

* 用户端不强制登录：每台浏览器/设备通过签名 Cookie 绑定一个 ``user_id``，
  避免所有设备共用同一个 ``u1``；首次请求可用 ``X-Device-Id`` 沿用旧 ID；
* 管理端：``/api/v1/admin/login`` 账号密码登录，签发 HttpOnly 签名 Cookie；
  ``/api/v1/knowledge/*`` 统一要求管理员会话；
* 不依赖额外库：HMAC-SHA256 签名 + base64url JSON；密钥来自 ``AUTH_SECRET``，
  未配置时自动生成并持久化到 ``data/.auth_secret``（跨重启保持稳定）。

注意：这是「设备级匿名区分 + 管理端口令」的轻量方案，不等同于正式的用户账号体系；
如需真正的多用户账号、找回密码、审计等，应接入宿主 App 的统一登录。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import HTTPException, Request, status

from .config.settings import ROOT_DIR, AppSettings

DEVICE_COOKIE = "art_mentor_device"
ADMIN_COOKIE = "art_mentor_admin"
DEVICE_TTL_SECONDS = 180 * 24 * 3600
ADMIN_TTL_SECONDS = 8 * 3600
_UID_RE = re.compile(r"^[A-Za-z0-9_.-]{2,64}$")
_SECRET_CACHE: Optional[bytes] = None


def auth_secret() -> bytes:
    """获取签名密钥：AUTH_SECRET 环境变量优先，否则持久化到 data/.auth_secret。"""
    global _SECRET_CACHE
    if _SECRET_CACHE is not None:
        return _SECRET_CACHE
    settings = AppSettings()
    raw = (settings.auth_secret or "").strip()
    if not raw:
        path: Path = ROOT_DIR / "data" / ".auth_secret"
        try:
            if path.exists():
                raw = path.read_text(encoding="utf-8").strip()
        except OSError:
            raw = ""
        if not raw:
            raw = secrets.token_urlsafe(48)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(raw, encoding="utf-8")
            except OSError:
                pass
    _SECRET_CACHE = raw.encode("utf-8")
    return _SECRET_CACHE


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(body: str) -> str:
    return hmac.new(auth_secret(), body.encode("ascii"), hashlib.sha256).hexdigest()


def _make_token(kind: str, subject: str, ttl_seconds: int) -> str:
    payload = {"k": kind, "sub": subject, "exp": int(time.time()) + int(ttl_seconds)}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body = _b64encode(raw)
    return f"{body}.{_sign(body)}"


def _verify_token(token: str, expected_kind: str) -> Optional[str]:
    if not token or "." not in token:
        return None
    try:
        body, signature = token.split(".", 1)
        if not hmac.compare_digest(signature, _sign(body)):
            return None
        payload: Dict[str, Any] = json.loads(_b64decode(body))
        if payload.get("k") != expected_kind:
            return None
        if int(payload.get("exp") or 0) < int(time.time()):
            return None
        subject = str(payload.get("sub") or "")
        return subject or None
    except Exception:  # noqa: BLE001 - 无效 token 一律视为未登录
        return None


def normalize_device_user_id(value: str) -> Optional[str]:
    """校验客户端提供的设备 user_id；非法值丢弃，由服务端重新生成。"""
    candidate = str(value or "").strip()
    return candidate if _UID_RE.fullmatch(candidate) else None


def new_device_user_id() -> str:
    return "dev-" + secrets.token_hex(8)


def make_device_token(user_id: str) -> str:
    return _make_token("device", user_id, DEVICE_TTL_SECONDS)


def verify_device_token(token: str) -> Optional[str]:
    subject = _verify_token(token, "device")
    if subject and _UID_RE.fullmatch(subject):
        return subject
    return None


def make_admin_token(username: str) -> str:
    return _make_token("admin", username, ADMIN_TTL_SECONDS)


def verify_admin_token(token: str) -> Optional[str]:
    return _verify_token(token, "admin")


def device_user_id(request: Request, fallback: str = "default_user") -> str:
    """当前请求的设备用户：中间件已解析时优先用它，否则回退到调用方传入值。"""
    uid = str(getattr(request.state, "device_user_id", "") or "").strip()
    return uid or fallback


def get_admin_username(request: Request) -> Optional[str]:
    return verify_admin_token(request.cookies.get(ADMIN_COOKIE, ""))


def require_admin(request: Request) -> str:
    username = get_admin_username(request)
    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="需要管理员登录",
        )
    return username


def verify_admin_credentials(username: str, password: str) -> bool:
    settings = AppSettings()
    expected_user = (settings.admin_username or "admin").strip()
    expected_pass = settings.admin_password or ""
    if not expected_pass:
        return False
    return hmac.compare_digest(
        str(username or "").encode("utf-8"), expected_user.encode("utf-8")
    ) and hmac.compare_digest(
        str(password or "").encode("utf-8"), expected_pass.encode("utf-8")
    )


def cookie_secure() -> bool:
    """生产环境（非 development）默认给 Cookie 加 Secure 标记。"""
    return not AppSettings().is_development


__all__ = [
    "DEVICE_COOKIE",
    "ADMIN_COOKIE",
    "DEVICE_TTL_SECONDS",
    "ADMIN_TTL_SECONDS",
    "auth_secret",
    "normalize_device_user_id",
    "new_device_user_id",
    "make_device_token",
    "verify_device_token",
    "make_admin_token",
    "verify_admin_token",
    "device_user_id",
    "get_admin_username",
    "require_admin",
    "verify_admin_credentials",
    "cookie_secure",
]
