"""Port of src/lib/collections/responses.ts (early, for invoicing.api.16): the HTTP answers of the collections and delivery routes."""

from typing import Any

from starlette.responses import Response

from api.common.errors import error_response_from_code
from api.companies.capabilities import capability_blocked_response
from api.companies.entitlement_keys import CAPABILITY
from api.invoices.collections_errors import CollectionsError, collections_envelope_code, collections_error_message
from api.logging import Logger


def collections_gate_response(code: str, status: int, log: Logger, request_id: str | None = None) -> Response:
  """The answer to a refused start path: the paywall's own 403 envelope for a missing capability (so the UI shows its upgrade
  note), the registry's COLLECTIONS_DISABLED (503) or COLLECTIONS_NOT_ACTIVE (409) otherwise."""
  if code == "CAPABILITY_REQUIRED":
    return capability_blocked_response(CAPABILITY.collections)
  return error_response_from_code(code, log, request_id=request_id, status=status)


def collections_error_response(error: CollectionsError, log: Logger, *, provider: str | None = None, request_id: str | None = None) -> Response:
  """The answer to a failed adapter call, worded with the provider's name. The service's own code travels in details."""
  details: dict[str, Any] = {"upstream_code": error.code, "retryable": error.retryable}
  return error_response_from_code(
    collections_envelope_code(error.code),
    log,
    request_id=request_id,
    message_sv=collections_error_message(error.code, provider=provider, locale="sv"),
    message_en=collections_error_message(error.code, provider=provider, locale="en"),
    details=details,
  )
