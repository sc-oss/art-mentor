"""Web 层设置（与 Agent 层配置分离）。

优先级：进程环境变量 > 项目根 .env > 代码默认值。
注意：Agent 侧配置由 `app.agent.config.AppConfig` 负责（环境变量 > config.json > 默认值）。
"""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parents[3]


class AppSettings(BaseSettings):
    """服务级设置（不再重复定义 Agent 配置项）。"""

    app_name: str = "art-mentor · 艺术生志愿填报助手"
    app_version: str = "0.1.0"
    app_env: str = "development"
    host: str = "0.0.0.0"
    port: int = 8000
    cors_allow_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    config_path: str = str(ROOT_DIR / "config.json")
    log_level: str = "INFO"
    reload: bool = False
    #: 管理端登录账号密码（ADMIN_PASSWORD 为空时管理端登录禁用）
    admin_username: str = "admin"
    admin_password: str = ""
    #: Cookie 签名密钥；留空时自动生成并持久化到 data/.auth_secret
    auth_secret: str = ""

    model_config = SettingsConfigDict(
        env_file=str(ROOT_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def version(self) -> str:
        return self.app_version

    def cors_origins(self) -> list[str]:
        return [item.strip() for item in self.cors_allow_origins.split(",") if item.strip()]

    @property
    def is_development(self) -> bool:
        return self.app_env.lower() in {"development", "dev", "local"}


__all__ = ["AppSettings", "ROOT_DIR"]
