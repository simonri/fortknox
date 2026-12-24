"""The tax routes. Importing the route files registers them on the module's one router."""

from api.tax import (
  assessment_notice_endpoints,  # noqa: F401 - registers the tax assessment notice routes
  calendar_feed_endpoints,  # noqa: F401 - registers the calendar feed routes
  skattekonto_payment_endpoints,  # noqa: F401 - registers the Skattekonto page's read of its bank payments
)
from api.tax.router import router

__all__ = ["router"]
