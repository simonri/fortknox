"""The bookkeeping module's one router. endpoints.py exposes it; the period, accrual and year-end route files register
on it too, so every bookkeeping route is on `api.bookkeeping.endpoints.router`."""

from fastapi import APIRouter

router = APIRouter(tags=["bookkeeping"])
