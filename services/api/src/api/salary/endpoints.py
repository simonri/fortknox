"""The salary module's routes (PLAN 4.9: Accounted's /api/salary/** and /api/payslip/** minus the /api prefix)."""

from fastapi import APIRouter

from api.salary.employee_endpoints import router as employee_router
from api.salary.register_endpoints import router as register_router
from api.salary.run_endpoints import router as run_router

router = APIRouter()
router.include_router(employee_router)
router.include_router(register_router)
router.include_router(run_router)
