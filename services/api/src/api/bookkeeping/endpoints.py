"""The bookkeeping routes. Importing the route files registers them on the module's one router."""

from api.bookkeeping import (
  accrual_endpoints,  # noqa: F401 - registers the accrual routes
  fix_cash_mismatch_endpoints,  # noqa: F401 - registers the cash-mismatch fix
  period_endpoints,  # noqa: F401 - registers the fiscal-period routes
  year_end_endpoints,  # noqa: F401 - registers the year-end routes
)
from api.bookkeeping.router import router

__all__ = ["router"]
