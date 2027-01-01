"""The agent module's routes. Each topic's file has a router of its own, included here."""

from fastapi import APIRouter

from api.agent.categorize_endpoints import router as categorize_router
from api.agent.chat_endpoints import router as chat_router
from api.agent.conversations_endpoints import router as conversations_router
from api.agent.knowledge_endpoints import router as knowledge_router
from api.agent.memory_endpoints import router as memory_router

router = APIRouter()
router.include_router(chat_router)
router.include_router(categorize_router)
router.include_router(conversations_router)
router.include_router(memory_router)
router.include_router(knowledge_router)
