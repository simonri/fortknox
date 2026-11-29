"""The salary module's one router; each *_endpoints.py file registers its routes on it."""

from fastapi import APIRouter

router = APIRouter(tags=["salary"])
