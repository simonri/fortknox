"""What the migration's route groups share (the module-level helpers of
src/extensions/general/arcim-migration/index.ts)."""

from typing import Any

import structlog
from starlette.requests import Request
from starlette.responses import JSONResponse

from api.common.error_messages import get_provider_resource_forbidden_message
from api.common.errors import error_response_from_code
from api.common.logger import create_logger
from api.migration_providers.provider_client import ConsentNotFoundError
from api.migration_providers.provider_errors import classify_provider_error, fortnox_error_message, is_provider_refusal
from api.supplier_invoices.inbox_common import read_json

EXTENSION_ID = "arcim-migration"
module_log = create_logger("extensions/arcim-migration")
response_log = structlog.get_logger("extensions/arcim-migration")
"""The same module log in the shape api.common.errors writes to."""


async def read_body(request: Request) -> dict[str, Any]:
  """`await request.json()`, destructured: a body that is no object has none of the fields, and null has none to
  destructure."""
  body = await read_json(request)
  if body is None:
    raise TypeError("Cannot destructure the request body: it is null")
  return body if isinstance(body, dict) else {}


def reason_of(error: BaseException) -> str:
  return str(error)


def provider_failure_response(error: BaseException, fallback_code: str) -> JSONResponse:
  """A failed provider call answered with its classified code, else with the caller's own. PROVIDER_RESOURCE_FORBIDDEN
  carries its message here instead of from the registry: the useful half is the provider's own sentence naming the
  register it refused, which only the error holds."""
  classified = classify_provider_error(error)
  details = {"reason": reason_of(error), "classified": classified or "unclassified"}
  if classified == "PROVIDER_RESOURCE_FORBIDDEN":
    reason = fortnox_error_message(error)
    return error_response_from_code(
      classified,
      response_log,
      details=details,
      status=403,
      message_sv=get_provider_resource_forbidden_message(reason, "sv"),
      message_en=get_provider_resource_forbidden_message(reason, "en"),
    )
  return error_response_from_code(classified or fallback_code, response_log, details=details)


def log_run_failure(log: Any, message: str, error: BaseException) -> None:
  """A provider's refusal is the customer's own state at the provider, answered with a typed 4xx that says what to do:
  a warning. Anything else stays an error."""
  if is_provider_refusal(error):
    log.warn(message, error)
  else:
    log.error(message, error)


def migrate_failure_response(error: BaseException, consent_id: str) -> JSONResponse:
  """A failed /migrate run, shared by the JSON path (returned as is) and the NDJSON path (the body re-sent as the
  terminal `error` event). A consent missing or owned by another company is the same 404."""
  if isinstance(error, ConsentNotFoundError):
    return error_response_from_code("PROVIDER_CONSENT_NOT_FOUND", response_log, details={"consentId": consent_id})
  return provider_failure_response(error, "PROVIDER_MIGRATE_FAILED")
