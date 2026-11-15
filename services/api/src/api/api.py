from fastapi import APIRouter

from api.audit.endpoints import router as audit_router
from api.auth.endpoints import router as auth_router
from api.common.endpoints import router as platform_router
from api.events.endpoints import router as events_router
from api.mcp.endpoints import router as mcp_router
from api.storage.endpoints import router as storage_router
from api.webhooks.endpoints import router as webhooks_router
from api.webhooks.endpoints import v1_router as webhooks_v1_router

router = APIRouter()

# Bessel's endpoints under /v1 (auth, MCP connector).
v1_router = APIRouter(prefix="/v1")
v1_router.include_router(auth_router)
v1_router.include_router(mcp_router)
# Accounted's /api/v1 surface, at /v1 and /api/v1 (PLAN section 1, decision 4).
v1_router.include_router(webhooks_v1_router)
router.include_router(webhooks_v1_router, prefix="/api/v1")
router.include_router(v1_router)

# Accounted's internal routes, at their paths minus /api (PLAN section 1, decision 4).
router.include_router(platform_router)
router.include_router(audit_router)
router.include_router(storage_router)
router.include_router(events_router)
router.include_router(webhooks_router)
