"""The dashboard's (session) door for an operation's failure (port of src/lib/operations/session.ts): the same code, details and Swedish
message the v1 and MCP doors answer, in the dashboard's `{error: {code, message, ...}}` envelope. Success shapes stay with each route: the
dashboard's response bodies predate the operation registry and the UI reads them as they are.

The one responder for every dashboard refusal: the customer, article and sales order doors answer through it too."""

from collections.abc import Mapping, Sequence
from typing import Any

from fastapi.responses import JSONResponse

from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.js_error import UNDEFINED


def session_failure_response(outcome: Any, log: Any, request_id: str | None, *, write_failure_codes: Sequence[str] = ()) -> JSONResponse:
  """sessionFailureResponse, for any of the services' outcome shapes (attributes, or the TS keys). A code in `write_failure_codes` is a
  failed database write (a customer or article write): its own envelope with the database reason, in Swedish, under details.reason, never
  the database error itself."""

  def field(*names: str) -> Any:
    for name in names:
      value = outcome.get(name) if isinstance(outcome, Mapping) else getattr(outcome, name, None)
      if value is not None:
        return value
    return None

  code = field("code")
  error = field("error")
  details = field("details")
  message_sv = field("message_sv", "messageSv")
  message_en = field("message_en", "messageEn")
  if code in write_failure_codes:
    return error_response_from_code(code, log, request_id=request_id, details={"reason": get_error_message(error)})
  if error is not None:
    return error_response(error, log, request_id=request_id, details=details if details is not None else UNDEFINED)
  return error_response_from_code(
    code,
    log,
    request_id=request_id,
    details=details if details is not None else UNDEFINED,
    message_sv=message_sv or None,
    message_en=message_en if message_sv and message_en else None,
    remediation=field("remediation") or None,
  )
