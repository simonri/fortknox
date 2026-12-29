"""The zettle module's routes: each file's own router, collected for api.api."""

from fastapi import APIRouter

from api.zettle import callback

router = APIRouter()
router.include_router(callback.router)
