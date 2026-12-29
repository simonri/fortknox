"""The woocommerce module's routes: each file's own router, collected for api.api."""

from fastapi import APIRouter

from api.woocommerce import callback, return_leg

router = APIRouter()
router.include_router(callback.router)
router.include_router(return_leg.router)
