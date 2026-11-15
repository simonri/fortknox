"""The structured error envelope (early part of lib/errors/structured-errors.ts and get-structured-error.ts).

    {"error": {"code", "message" (Swedish), "message_en", "remediation"?, "requestId"?, "details"?}}

Only the codes and paths platform.api.01 needs are here; platform.api.04/05 port the full registry and the
dispatch (bookkeeping errors, pydantic validation, Postgres errors, foreign-key refusals) onto this module.
"""

from dataclasses import dataclass
from typing import Any

import structlog
from fastapi.responses import JSONResponse

from api.logging import Logger


@dataclass(frozen=True, slots=True)
class StructuredErrorEntry:
  http_status: int
  message_sv: str
  message_en: str
  remediation: dict[str, Any] | None = None
  retryable: bool = False


STRUCTURED_ERRORS: dict[str, StructuredErrorEntry] = {
  "UNKNOWN_ERROR": StructuredErrorEntry(500, "Något gick fel. Försök igen.", "An unexpected error occurred."),
  "INTERNAL_ERROR": StructuredErrorEntry(500, "Ett oväntat serverfel uppstod. Försök igen senare.", "Internal server error."),
  "VALIDATION_ERROR": StructuredErrorEntry(400, "Förfrågan innehåller ogiltiga uppgifter.", "Validation error."),
  "UNAUTHORIZED": StructuredErrorEntry(401, "Din session har gått ut. Logga in igen.", "Authentication required."),
  "FORBIDDEN": StructuredErrorEntry(403, "Du har inte behörighet att utföra denna åtgärd.", "Insufficient permissions."),
  "COMPANY_CONTEXT_MISSING": StructuredErrorEntry(
    400, "Ingen aktiv företagskontext. Välj ett företag och försök igen.", "No active company context resolved for the request."
  ),
  # Same-origin storage proxy (/storage): signed storage URLs served from the API's own host for agent sandboxes
  # that only reach the MCP host.
  "STORAGE_PROXY_UNSUPPORTED_PATH": StructuredErrorEntry(404, "Sökvägen stöds inte av lagringsproxyn.", "The storage proxy does not serve this path."),
  "STORAGE_PROXY_TOKEN_REQUIRED": StructuredErrorEntry(400, "Länken saknar sin signerade token.", "The link is missing its signed token."),
  "STORAGE_PROXY_BODY_TOO_LARGE": StructuredErrorEntry(
    413, "Filen är för stor för att laddas upp via länken.", "The file is too large to upload through this link."
  ),
  "STORAGE_PROXY_UNCONFIGURED": StructuredErrorEntry(503, "Lagringen är inte konfigurerad på den här servern.", "Storage is not configured on this server."),
  "STORAGE_PROXY_UPSTREAM_UNAVAILABLE": StructuredErrorEntry(502, "Lagringen svarade inte.", "Storage did not respond."),
}


def entry_for(code: str) -> StructuredErrorEntry:
  return STRUCTURED_ERRORS.get(code) or STRUCTURED_ERRORS["UNKNOWN_ERROR"]


def _log_at_level(log: Logger, status: int, message: str, error: BaseException | str | None, request_id: str | None) -> None:
  fields: dict[str, Any] = {"requestId": request_id} if request_id else {}
  if isinstance(error, BaseException):
    fields["error"] = repr(error)
  elif error:
    fields["reason"] = error
  if status >= 500:
    log.error(message, **fields)
  else:
    log.warning(message, **fields)


def build_response(code: str, entry: StructuredErrorEntry, request_id: str | None = None, details: Any = None) -> JSONResponse:
  error: dict[str, Any] = {"code": code, "message": entry.message_sv, "message_en": entry.message_en}
  if entry.remediation:
    error["remediation"] = entry.remediation
  if request_id:
    error["requestId"] = request_id
  if details is not None:
    error["details"] = details
  response = JSONResponse({"error": error}, status_code=entry.http_status)
  if request_id:
    response.headers["X-Request-Id"] = request_id
  return response


def error_response_from_code(
  code: str,
  log: Logger | None = None,
  *,
  status: int | None = None,
  request_id: str | None = None,
  details: Any = None,
  reason: str | None = None,
  message_sv: str | None = None,
  message_en: str | None = None,
) -> JSONResponse:
  """The envelope for a failure the route already knows (errorResponseFromCode). `message_sv`/`message_en` are a
  sentence written for this failure, in place of the registry's."""
  entry = entry_for(code)
  http_status = status if status is not None else entry.http_status
  _log_at_level(log or structlog.get_logger(), http_status, code, reason or entry.message_en, request_id)
  return build_response(
    code,
    StructuredErrorEntry(http_status, message_sv or entry.message_sv, message_en or entry.message_en, entry.remediation, entry.retryable),
    request_id,
    details,
  )


def error_response(error: BaseException, log: Logger | None = None, *, request_id: str | None = None, details: Any = None) -> JSONResponse:
  """The envelope for an unexpected failure (errorResponse's fallback branch: INTERNAL_ERROR). The typed branches
  arrive with platform.api.04."""
  entry = entry_for("INTERNAL_ERROR")
  _log_at_level(log or structlog.get_logger(), entry.http_status, "unhandled error", error, request_id)
  return build_response("INTERNAL_ERROR", entry, request_id, details)
