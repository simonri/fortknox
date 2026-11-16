"""The bookkeeping routes. Importing the route files registers them on the module's one router."""

from api.bookkeeping import (
  accrual_endpoints,  # noqa: F401 - registers the accrual routes
  fix_cash_mismatch_endpoints,  # noqa: F401 - registers the cash-mismatch fix
  journal_correction_endpoints,  # noqa: F401 - registers the rättelse, references and transactions routes
  journal_entry_endpoints,  # noqa: F401 - registers the verifikat, voucher-gap and voucher-sequence routes
  journal_list_endpoints,  # noqa: F401 - registers the verifikat list/create and "Inget underlag krävs" routes
  period_endpoints,  # noqa: F401 - registers the fiscal-period routes
  rules_endpoints,  # noqa: F401 - registers the Regler routes
  year_end_endpoints,  # noqa: F401 - registers the year-end routes
)
from api.bookkeeping.router import router

__all__ = ["router"]
