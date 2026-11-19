"""The salary module's routes (PLAN 4.9: Accounted's /api/salary/** and /api/payslip/** minus the /api prefix)."""

from fastapi import APIRouter

from api.salary.employee_endpoints import router as employee_router

router = APIRouter()
router.include_router(employee_router)
