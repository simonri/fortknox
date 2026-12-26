"""The audit of every outbound Skatteverket call (src/extensions/general/skatteverket/lib/audit.ts).

The transport (api_client.py) writes exactly one row per call, so no caller can forget to audit and none can audit twice.
The only other writer is the AGI kontrollera routes, for the 'validation_error' rows of a payload they refuse themselves."""

from typing import Literal, NamedTuple

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.logger import create_logger
from api.skatteverket.token_store import written

log = create_logger("skatteverket-audit")

type SkvAuditOutcome = Literal["ok", "validation_error", "skv_error", "auth_error", "internal_error"]
type SkvAuthMode = Literal["user", "system"]


class SkvAuditActor(NamedTuple):
  """Who a call is recorded against. `user_id` is None for a call the system made with no user."""

  company_id: str
  user_id: str | None


async def write_skatteverket_audit(
  session: AsyncSession,
  actor: SkvAuditActor,
  *,
  endpoint: str,
  auth_mode: SkvAuthMode,
  outcome: SkvAuditOutcome,
  ag_registrerad_id: str | None = None,
  redovisningsperiod: str | None = None,
  response_status: int | None = None,
  skv_status: str | None = None,
  request_size_bytes: int | None = None,
  correlation_id: str | None = None,
  error_message: str | None = None,
) -> None:
  """Append an immutable row to skatteverket_api_audit_log, kept whatever the caller does next: the call has been made. A
  failure is only logged, so an audit outage does not break the filing flow."""

  async def write() -> None:
    await session.execute(
      text("""
        INSERT INTO skatteverket_api_audit_log (company_id, user_id, endpoint, ag_registered_id, redovisningsperiod, outcome,
          response_status, skv_status, request_size_bytes, correlation_id, error_message, auth_mode)
        VALUES (:company_id, :user_id, :endpoint, :ag, :period, :outcome, :response_status, :skv_status, :size, :correlation_id, :error, :auth_mode)
      """),
      {
        "company_id": actor.company_id,
        "user_id": actor.user_id,
        "endpoint": endpoint,
        "ag": ag_registrerad_id,
        "period": redovisningsperiod,
        "outcome": outcome,
        "response_status": response_status,
        "skv_status": skv_status,
        "size": request_size_bytes,
        "correlation_id": correlation_id,
        "error": error_message,
        "auth_mode": auth_mode,
      },
    )

  try:
    await written(session, write)
  except DBAPIError as e:
    log.error(  # noqa: TRY400 - the TS log.error
      "skatteverket_api_audit_log insert failed",
      {"companyId": actor.company_id, "endpoint": endpoint, "outcome": outcome, "correlationId": correlation_id, "error": pg_error_message(e)},
    )
  except Exception as e:
    log.error(  # noqa: TRY400 - the TS log.error
      "skatteverket_api_audit_log insert threw",
      {"companyId": actor.company_id, "endpoint": endpoint, "correlationId": correlation_id, "error": str(e)},
    )
