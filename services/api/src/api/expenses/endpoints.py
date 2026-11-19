"""The expenses package's routes (purchasing): körjournal (/mileage), utlägg (/expense-claims) and the receipt hunt
(/receipt-hunt), registered on api.expenses.router by each endpoint module."""

from api.expenses import (
  claim_endpoints,  # noqa: F401 - registers /expense-claims
  mileage_endpoints,  # noqa: F401 - registers /mileage
  receipt_hunt_endpoints,  # noqa: F401 - registers /receipt-hunt
)
from api.expenses.router import router

__all__ = ["router"]
