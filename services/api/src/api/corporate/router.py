"""The corporate module's one router: endpoints.py exposes it, and every route file registers on it."""

from fastapi import APIRouter

router = APIRouter(tags=["corporate"])
