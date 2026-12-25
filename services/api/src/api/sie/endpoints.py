"""The import routes' router (src/app/api/import/**). Each import's own endpoints module registers its routes on it, and
api.api imports those modules."""

from fastapi import APIRouter

router = APIRouter(tags=["import"])
