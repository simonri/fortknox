"""The stripe_payments module's routes: each file's own router, collected for api.api."""

from fastapi import APIRouter

from api.stripe_payments import callback

router = APIRouter()
router.include_router(callback.router)
