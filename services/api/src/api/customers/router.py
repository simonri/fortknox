"""The customers module's one router: endpoints.py and card_action_endpoints.py register their routes on it."""

from fastapi import APIRouter

router = APIRouter(tags=["customers"])
