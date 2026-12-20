"""路由层导出。"""

from .admin_router import router as admin_router
from .chat_router import router as chat_router
from .health_router import router as health_router
from .knowledge_router import router as knowledge_router
from .meta_router import profile_router, router as meta_router

__all__ = [
    "admin_router",
    "chat_router",
    "health_router",
    "knowledge_router",
    "meta_router",
    "profile_router",
]
