"""One translation from what the Bolaget services and the database refuse to an operation failure (port of
src/lib/bolaget/errors.ts): the code of the error registry and, where the refusal names the shares or the entry, its Swedish
sentence."""

from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Concatenate, Final

from sqlalchemy.exc import DBAPIError

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_message
from api.corporate.people import PartyRefError
from api.corporate.register_state import ShareRegisterError

# Codes the database raises as `CODE: text`.
_DB_CODES: Final = (
  "SHARE_REGISTER_RANGE_TAKEN",
  "SHARE_REGISTER_NOT_HELD",
  "SHARE_REGISTER_RATIO_MISALIGNED",
  "SHARE_REGISTER_APPEND_ONLY",
  "SHARE_REGISTER_AVSTAMNINGSBOLAG",
  "SHARE_REGISTER_CORRECTION_INVALID",
  "SHARE_REGISTER_STALE",
  "SHARE_REGISTER_SETUP_COMPLETE",
  "SHARE_REGISTER_EMPTY",
  "SHARE_REGISTER_HOLDER_ADMIN_ONLY",
  "BOLAGET_DATES_INVALID",
  "COMPANY_ROLE_APPEND_ONLY",
  "COMPANY_ROLE_ALREADY_ENDED",
  "BENEFICIAL_OWNER_APPEND_ONLY",
)


class OperationRefused(Exception):
  """A refusal from inside a step of an operation, answered as it is."""

  def __init__(self, outcome: OperationOutcome) -> None:
    self.outcome = outcome
    super().__init__(outcome.code)


def bolaget_failure(error: Exception) -> OperationOutcome:
  if isinstance(error, OperationRefused):
    return error.outcome
  if isinstance(error, ShareRegisterError):
    details = {"event_number": error.event_number} if error.event_number is not None else None
    return OperationOutcome(ok=False, code=error.code, message_sv=str(error), details=details)
  if isinstance(error, PartyRefError):
    return OperationOutcome(ok=False, code=error.code, message_sv=str(error))
  message = pg_error_message(error) if isinstance(error, DBAPIError) else str(error)
  code = next((c for c in _DB_CODES if c in message), None)
  if code:
    return OperationOutcome(ok=False, code=code)
  return OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=error)


def answered_operation[**P](
  failure: Callable[[Exception], OperationOutcome], operation: Callable[Concatenate[OperationContext, P], Awaitable[OperationOutcome]]
) -> Callable[Concatenate[OperationContext, P], Awaitable[OperationOutcome]]:
  """A service whose writes stand or fall together: it runs in one savepoint, and what it raises is answered as `failure` says."""

  @wraps(operation)
  async def answered(ctx: OperationContext, *args: P.args, **kwargs: P.kwargs) -> OperationOutcome:
    try:
      async with ctx.session.begin_nested():
        return await operation(ctx, *args, **kwargs)
    except Exception as error:
      return failure(error)

  return answered


def bolaget_operation[**P](
  operation: Callable[Concatenate[OperationContext, P], Awaitable[OperationOutcome]],
) -> Callable[Concatenate[OperationContext, P], Awaitable[OperationOutcome]]:
  """A register service that answers what it raises as its failure, its writes in one savepoint."""
  return answered_operation(bolaget_failure, operation)
