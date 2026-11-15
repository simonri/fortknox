from fastapi import APIRouter

from api.auth.endpoints import router as auth_router
from api.mcp.endpoints import router as mcp_router

router = APIRouter(prefix="/v1")

router.include_router(auth_router)
router.include_router(mcp_router)
