"""The bookkeeping routes. Importing the route files registers them on the module's one router."""

from api.bookkeeping import (
  accrual_endpoints,  # noqa: F401 - registers the accrual routes
  bokslut_endpoints,  # noqa: F401 - registers the reopen, declaration, deferred tax and IB-from-SIE routes of a year
  booking_screen_endpoints,  # noqa: F401 - registers the read behind the booking screen
  journal_correction_endpoints,  # noqa: F401 - registers the rättelse, references and transactions routes
  journal_entry_endpoints,  # noqa: F401 - registers the verifikat, voucher-gap and voucher-sequence routes
  journal_list_endpoints,  # noqa: F401 - registers the verifikat list/create and "Inget underlag krävs" routes
  k3_endpoints,  # noqa: F401 - registers the pågående arbeten, leasing, K3 transition and month-end valuta routes
  period_endpoints,  # noqa: F401 - registers the fiscal-period routes
  proposal_preview_endpoints,  # noqa: F401 - registers the booking proposal preview route
  rules_endpoints,  # noqa: F401 - registers the Regler and Spärrar routes
  stock_count_endpoints,  # noqa: F401 - registers the inventeringslista routes
  tax_loss_endpoints,  # noqa: F401 - registers the underskottsregister routes
  year_end_endpoints,  # noqa: F401 - registers the year-end routes
)
from api.bookkeeping.router import router

__all__ = ["router"]
