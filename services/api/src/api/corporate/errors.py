"""One translation from what the Bolaget services and the database refuse to an operation failure (port of
src/lib/bolaget/errors.ts): the code of the error registry and, where the refusal names the shares or the entry, its Swedish
sentence."""

from typing import Final

from sqlalchemy.exc import DBAPIError

from api.bookkeeping.fiscal_year_service import OperationOutcome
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


def bolaget_failure(error: Exception) -> OperationOutcome:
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
