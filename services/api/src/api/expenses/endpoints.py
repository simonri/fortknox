"""The expenses package's routes (purchasing): körjournal (/mileage), utlägg (/expense-claims) and the receipt hunt
(/receipt-hunt)."""

from fastapi import APIRouter

from api.expenses.mileage_endpoints import router as mileage_router

router = APIRouter()
router.include_router(mileage_router)
