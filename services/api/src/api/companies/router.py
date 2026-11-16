"""The companies module's one router. endpoints.py exposes it; the member, settings and Peppol route files register
on it too, so every company route is on `api.companies.endpoints.router`."""

from fastapi import APIRouter

router = APIRouter(tags=["companies"])
