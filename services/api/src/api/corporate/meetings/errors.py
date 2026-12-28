"""The meeting services' failures (port of src/lib/bolaget/meetings/errors.ts): a typed error the services raise for what they refuse
themselves, and one translation of those and of the database's refusals to an operation failure."""

from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any, Concatenate, Final, Literal

from sqlalchemy.exc import DBAPIError

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_error_message
from api.corporate.capital.values import refused
from api.corporate.errors import bolaget_failure

type MeetingErrorCode = Literal[
  "CORPORATE_MEETING_NOT_FOUND",
  "CORPORATE_DECISION_NOT_FOUND",
  "CORPORATE_MEETING_LOCKED",
  "CORPORATE_MEETING_NOT_HELD",
  "CORPORATE_MEETING_NOT_DRAFT",
  "CORPORATE_MEETING_ALREADY_HELD",
  "CORPORATE_MEETING_IN_FUTURE",
  "CORPORATE_MEETING_FISCAL_PERIOD_REQUIRED",
  "CORPORATE_MEETING_FISCAL_PERIOD_NOT_FOUND",
  "CORPORATE_DECISION_PAYLOAD_INVALID",
  "CORPORATE_MEETING_SIGNING_PENDING",
  "CORPORATE_MEETING_SIGNERS_MISSING",
  "CORPORATE_MEETING_FILE_INVALID",
]


class MeetingError(Exception):
  """`message`: the Swedish sentence, when the refusal says more than the registry's entry for the code."""

  def __init__(self, code: MeetingErrorCode, message: str | None = None, details: dict[str, Any] | None = None) -> None:
    self.code = code
    self.details = details
    super().__init__(code if message is None else message)


# Codes the database raises as `CODE: text`.
_DB_CODES: Final[tuple[MeetingErrorCode, ...]] = ("CORPORATE_MEETING_LOCKED", "CORPORATE_MEETING_NOT_HELD", "CORPORATE_MEETING_NOT_FOUND")


def meeting_failure(error: Exception) -> OperationOutcome:
  if isinstance(error, MeetingError):
    message = str(error)
    return refused(error.code, message if message != error.code else None, error.details)
  message = pg_error_message(error) if isinstance(error, DBAPIError) else str(error)
  code = next((c for c in _DB_CODES if c in message), None)
  return refused(code) if code else bolaget_failure(error)


def meeting_operation[**P](
  operation: Callable[Concatenate[OperationContext, P], Awaitable[OperationOutcome]],
) -> Callable[Concatenate[OperationContext, P], Awaitable[OperationOutcome]]:
  """A service whose writes stand or fall together: it runs in one savepoint, and what it raises is answered as its failure."""

  @wraps(operation)
  async def answered(ctx: OperationContext, *args: P.args, **kwargs: P.kwargs) -> OperationOutcome:
    try:
      async with ctx.session.begin_nested():
        return await operation(ctx, *args, **kwargs)
    except Exception as error:
      return meeting_failure(error)

  return answered
