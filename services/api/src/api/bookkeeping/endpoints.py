"""The bookkeeping routes. Importing the route files registers them on the module's one router."""

from api.bookkeeping import period_endpoints  # noqa: F401 - registers the fiscal-period routes
from api.bookkeeping.router import router

__all__ = ["router"]
