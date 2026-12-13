"""art-mentor 后端（FastAPI）。"""

from .config import AppSettings
from .service import get_chat_service

__all__ = ["AppSettings", "get_chat_service"]
