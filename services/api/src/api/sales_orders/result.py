"""src/lib/sales-orders/result.ts and respond.ts (ported early by invoicing.api.01): the kundorder services' result
shape. A domain failure carries a structured-error code and an unexpected database failure the raw error, both
answered through the dashboard's one responder (session_failure_response), so the routes and the MCP commit executor translate identically."""

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping.rows import pg_error_message


@dataclass(slots=True)
class ServiceResult:
  ok: bool
  code: str | None = None
  details: dict[str, Any] | None = None
  db_error: Exception | None = None
  order: dict[str, Any] | None = None
  extra: dict[str, Any] = field(default_factory=dict)


def fail(code: str, details: dict[str, Any] | None = None) -> ServiceResult:
  return ServiceResult(ok=False, code=code, details=details)


def fail_db(db_error: Exception) -> ServiceResult:
  return ServiceResult(ok=False, db_error=db_error)


def code_from_pg_error(error: Any) -> str | None:
  """Map a Postgres guard's message onto the structured code the service pre-check uses (a race that slipped past)."""
  if isinstance(error, DBAPIError):
    message = pg_error_message(error)
  else:
    message = str(getattr(error, "message", "") or "")
  if "SALES_ORDER_OVER_INVOICED" in message:
    return "SALES_ORDER_OVER_INVOICED"
  if "SALES_ORDER_QUANTITY_BELOW_INVOICED" in message:
    return "SALES_ORDER_QUANTITY_BELOW_INVOICED"
  if "sales_order_items_delivered_within_ordered" in message:
    return "SALES_ORDER_OVER_DELIVERED"
  if "SALES_ORDER_ITEM_NOT_FOUND" in message:
    return "SALES_ORDER_LINE_NOT_FOUND"
  if "uq_sales_orders_one_live_per_source" in message:
    return "SALES_ORDER_SOURCE_ALREADY_CONVERTED"
  if "INVOICE_QUOTE_ALREADY_INVOICED" in message:
    return "INVOICE_QUOTE_ALREADY_INVOICED"
  if "invoice_items_sales_order_item_id_fkey" in message:
    return "SALES_ORDER_LINE_LOCKED"
  if "invoices_sales_order_id_fkey" in message:
    return "SALES_ORDER_HAS_INVOICES"
  return None


def service_failure_response(failure: ServiceResult, log: Any, request_id: str | None = None) -> Response:
  """respond.ts serviceFailureResponse: the failure on the canonical error envelope (session_failure_response)."""
  outcome: dict[str, Any] = {"code": failure.code, "details": failure.details}
  if failure.db_error is not None or failure.code is None:
    outcome = {"code": "INTERNAL_ERROR", "error": failure.db_error or RuntimeError("unknown database error")}
  return operations.session_failure_response(outcome, log, request_id)
