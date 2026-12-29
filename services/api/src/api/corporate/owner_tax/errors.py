"""What the owner tax services answer when something is refused below them (ownerTaxFailure of src/lib/bolaget/owner-tax/loans.ts)."""

from collections.abc import Awaitable, Callable
from typing import Concatenate, Final

from sqlalchemy.exc import DBAPIError

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_message
from api.corporate.capital.values import refused
from api.corporate.errors import answered_operation, bolaget_failure

# Codes the owner tax tables raise as `CODE: text`.
_DB_CODES: Final = ("OWNER_LOAN_APPEND_ONLY",)


def owner_tax_failure(error: Exception) -> OperationOutcome:
  message = pg_error_message(error) if isinstance(error, DBAPIError) else str(error)
  code = next((c for c in _DB_CODES if c in message), None)
  return refused(code) if code else bolaget_failure(error)


def owner_tax_operation[**P](
  operation: Callable[Concatenate[OperationContext, P], Awaitable[OperationOutcome]],
) -> Callable[Concatenate[OperationContext, P], Awaitable[OperationOutcome]]:
  """A service that answers what it raises as its failure, its writes in one savepoint."""
  return answered_operation(owner_tax_failure, operation)
