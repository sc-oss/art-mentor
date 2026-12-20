"""管理端账号密码登录（签发 HttpOnly 会话 Cookie）。"""

from __future__ import annotations

import threading
import time
from typing import Dict, List

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.backend.auth import (
    ADMIN_COOKIE,
    ADMIN_TTL_SECONDS,
    cookie_secure,
    get_admin_username,
    make_admin_token,
    verify_admin_credentials,
)
from app.backend.config import AppSettings

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

#: 简单登录限速：每个 IP 5 分钟内最多 5 次失败
_MAX_FAILURES = 5
_FAILURE_WINDOW_SECONDS = 300.0
_FAILURES: Dict[str, List[float]] = {}
_FAILURES_LOCK = threading.Lock()


class AdminLoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class AdminLoginResponse(BaseModel):
    ok: bool = True
    username: str


class AdminLogoutResponse(BaseModel):
    ok: bool = True


class AdminMeResponse(BaseModel):
    authenticated: bool
    username: str = ""


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _failures_for(key: str, now: float) -> List[float]:
    recent = [t for t in _FAILURES.get(key, []) if now - t < _FAILURE_WINDOW_SECONDS]
    if recent:
        _FAILURES[key] = recent
    else:
        _FAILURES.pop(key, None)
    return recent


@router.post("/login", response_model=AdminLoginResponse, summary="管理员登录")
async def login(request: AdminLoginRequest, http_request: Request, response: Response) -> AdminLoginResponse:
    settings = AppSettings()
    if not (settings.admin_password or "").strip():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="管理端未配置 ADMIN_PASSWORD",
        )

    key = _client_key(http_request)
    now = time.time()
    with _FAILURES_LOCK:
        recent = _failures_for(key, now)
        if len(recent) >= _MAX_FAILURES:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="登录尝试次数过多，请稍后再试",
            )

    if not verify_admin_credentials(request.username, request.password):
        with _FAILURES_LOCK:
            _FAILURES.setdefault(key, []).append(now)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="账号或密码错误",
        )

    with _FAILURES_LOCK:
        _FAILURES.pop(key, None)
    username = (settings.admin_username or "admin").strip()
    response.set_cookie(
        key=ADMIN_COOKIE,
        value=make_admin_token(username),
        max_age=ADMIN_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=cookie_secure(),
        path="/",
    )
    return AdminLoginResponse(ok=True, username=username)


@router.post("/logout", response_model=AdminLogoutResponse, summary="管理员退出登录")
async def logout(response: Response) -> AdminLogoutResponse:
    response.delete_cookie(key=ADMIN_COOKIE, path="/")
    return AdminLogoutResponse(ok=True)


@router.get("/me", response_model=AdminMeResponse, summary="当前管理员登录状态")
async def me(request: Request) -> AdminMeResponse:
    username = get_admin_username(request)
    return AdminMeResponse(authenticated=bool(username), username=username or "")


__all__ = ["router"]
