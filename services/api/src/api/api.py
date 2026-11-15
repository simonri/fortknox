from fastapi import APIRouter

from api.audit.endpoints import router as audit_router
from api.auth.endpoints import router as auth_router
from api.common.endpoints import router as platform_router
from api.companies.endpoints import router as companies_router
from api.companies.members_endpoints import router as company_members_router
from api.companies.peppol_endpoints import router as peppol_settings_router
from api.companies.settings_endpoints import router as company_settings_router
from api.mcp.endpoints import router as mcp_router
from api.teams.endpoints import router as teams_router
from api.storage.endpoints import router as storage_router

router = APIRouter()

# Bessel's endpoints under /v1 (auth, MCP connector).
v1_router = APIRouter(prefix="/v1")
v1_router.include_router(auth_router)
v1_router.include_router(mcp_router)
router.include_router(v1_router)

# Accounted's internal routes, at their paths minus /api (PLAN section 1, decision 4).
router.include_router(platform_router)
router.include_router(audit_router)
router.include_router(storage_router)
router.include_router(companies_router)
router.include_router(company_members_router)
router.include_router(company_settings_router)
router.include_router(peppol_settings_router)
router.include_router(teams_router)
