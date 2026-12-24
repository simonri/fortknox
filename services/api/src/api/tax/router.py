"""The tax module's one router. endpoints.py exposes it; every tax route file registers on it."""

from fastapi import APIRouter

router = APIRouter(tags=["tax"])
