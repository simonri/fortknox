"""The parties module's one router: endpoints.py and register_endpoints.py register their routes on it."""

from fastapi import APIRouter

router = APIRouter(tags=["parties"])
