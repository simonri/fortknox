"""The agent module's router; each `*_endpoints.py` registers its routes on it (api.agent.endpoints imports them all)."""

from fastapi import APIRouter

router = APIRouter(tags=["agent"])
