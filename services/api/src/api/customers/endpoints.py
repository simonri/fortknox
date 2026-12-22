"""Customer register routes (ports of src/app/api/customers/** and src/app/api/export/customers, parties.api.01):

  GET    /customers                        the roster: non-archived customers, Swedish name order, personnummer masked
  POST   /customers                        create a customer (api.customers.commands)
  GET    /customers/{id}                   one customer with its invoices
  PATCH  /customers/{id}                   sparse update (api.customers.commands)
  DELETE /customers/{id}                   delete a customer nothing needs (delete guard, crm#263)
  GET    /customers/{id}/personal-number   the full personnummer behind the mask (writers only, logged)
  GET    /export/customers                 the register as xlsx (default) or csv (?format=csv)

Every read surface returns the personnummer as '********-1234' (or '********-????' when it cannot be decrypted); the
reveal route is the one drill-in.
"""

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.api_schemas.parties import CreateCustomerSchema, UpdateCustomerSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.port_stub import PortStub
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.customers import commands
from api.customers.delete_guard import check_customer_deletable
from api.customers.mask_personal_number import mask_customer_personal_number
from api.customers.personal_number_shape import org_number_is_personal_identifier
from api.customers.protect_personal_number import mask_customer_row, mask_stored_customer_personal_number, reveal_stored_customer_personal_number
from api.customers.router import router
from api.parties.exports import export_response, register_export
from api.parties.rows import attempt, json_rows, select_rows, sqlstate
from api.reports import service as xlsx
from api.sie import service as register

# A non-uuid id (the browser on /customers/new) can never match a row: 404 before any query.
CUSTOMER_ID_PARAMS = {"customer_id": "CUSTOMER_NOT_FOUND"}


def _operation(ctx: RouteContext, log: Any) -> OperationContext:
  return OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=log)


@router.get("/customers", summary="List the customer roster", response_model=None)
@with_route_context("customer.list")
async def list_customers(ctx: RouteContext) -> Response:
  """Archived rows (soft-deleted via the v1 API) stay in the table for BFL retention but are not part of the roster:
  the same `archived_at IS NULL` filter as the v1 list. Sorted by name as localeCompare(..., 'sv') did (Postgres' ICU
  sv-SE collation), ties in id order; each row's personnummer masked."""
  result = await attempt(
    ctx.session,
    """
      SELECT * FROM customers WHERE company_id = :c AND archived_at IS NULL
      ORDER BY coalesce(name, '') COLLATE "sv-SE-x-icu", id
    """,
    {"c": ctx.company_id},
  )
  if result.error is not None:
    ctx.log.error("customer list failed", error=str(result.error))
    return error_response(result.error, ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": [mask_customer_row(row) for row in json_rows(result)]})


@router.post("/customers", summary="Create a customer", response_model=None)
@with_route_context("customer.create", require_write=True)
async def create_customer(request: Request, ctx: RouteContext) -> Response:
  try:
    body = zod_output(await validate_body(request, CreateCustomerSchema, log=ctx.log, operation="customer.create"))
  except ValidationFailed as failed:
    return failed.response

  outcome = await commands.create_customer(_operation(ctx, ctx.log), body)
  if not outcome.ok:
    return commands.customer_failure_response(outcome, ctx.log, ctx.request_id)
  return JSONResponse({"data": outcome.data})


# The status line columns: the customer card says what the invoice list says.
CARD_INVOICE_COLUMNS = (
  "id",
  "invoice_number",
  "external_invoice_number",
  "invoice_date",
  "due_date",
  "status",
  "total",
  "currency",
  "ore_rounding",
  "remaining_amount",
  "paid_at",
  "document_type",
  "credited_invoice_id",
  "credit_undone_at",
  "is_self_billed",
  "quote_status",
  "valid_until",
)


@router.get("/customers/{customer_id}", summary="Get one customer with its invoices", response_model=None)
@with_route_context("customer.get", uuid_params=CUSTOMER_ID_PARAMS)
async def get_customer(ctx: RouteContext, customer_id: str) -> Response:
  op_log = ctx.log.bind(customerId=customer_id)
  found = await select_rows(ctx.session, "customers", {"id": customer_id, "company_id": ctx.company_id})
  if found.error is not None:
    op_log.error("customer fetch failed", error=str(found.error))
    return error_response_from_code("INTERNAL_ERROR", op_log, request_id=ctx.request_id, details={"reason": get_error_message(found.error)})
  if len(found.rows) != 1:
    return error_response_from_code("CUSTOMER_NOT_FOUND", op_log, request_id=ctx.request_id)

  linked = await select_rows(
    ctx.session,
    "invoices",
    {"customer_id": customer_id, "company_id": ctx.company_id},
    columns=", ".join(CARD_INVOICE_COLUMNS),
    order="invoice_date DESC, id ASC",
  )
  if linked.error is not None:
    raise linked.error
  return JSONResponse({"data": {**mask_customer_row(json_rows(found)[0]), "invoices": json_rows(linked)}})


@router.patch("/customers/{customer_id}", summary="Update a customer", response_model=None)
@with_route_context("customer.update", require_write=True, uuid_params=CUSTOMER_ID_PARAMS)
async def update_customer(request: Request, ctx: RouteContext, customer_id: str) -> Response:
  op_log = ctx.log.bind(customerId=customer_id)
  try:
    body = zod_output(await validate_body(request, UpdateCustomerSchema, log=op_log, operation="customer.update"))
  except ValidationFailed as failed:
    return failed.response

  outcome = await commands.update_customer(_operation(ctx, op_log), customer_id, body)
  if not outcome.ok:
    return commands.customer_failure_response(outcome, op_log, ctx.request_id)
  return JSONResponse({"data": outcome.data})


@router.delete("/customers/{customer_id}", summary="Delete a customer nothing needs", response_model=None)
@with_route_context("customer.delete", require_write=True, uuid_params=CUSTOMER_ID_PARAMS)
async def delete_customer(ctx: RouteContext, customer_id: str) -> Response:
  """invoices, sales_orders, projects and deadlines reference customers ON DELETE SET NULL, so the delete itself never
  refuses: it would leave invoices without their buyer (crm#263). Refused while anything that needs the customer
  still points at it."""
  op_log = ctx.log.bind(customerId=customer_id)
  check = await check_customer_deletable(ctx.session, ctx.company_id, customer_id)
  if not check.deletable:
    assert check.code is not None
    return error_response_from_code(check.code, op_log, request_id=ctx.request_id, details={"dependents": check.dependents.to_dict()})

  deleted = await attempt(
    ctx.session,
    "DELETE FROM customers WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c RETURNING id",
    {"id": customer_id, "c": ctx.company_id},
  )
  if deleted.error is not None:
    if sqlstate(deleted.error) == "23503":
      return error_response_from_code("CUSTOMER_HAS_INVOICES", op_log, request_id=ctx.request_id)
    op_log.error("customer delete failed", error=str(deleted.error))
    return error_response_from_code("CUSTOMER_DELETE_FAILED", op_log, request_id=ctx.request_id, details={"reason": get_error_message(deleted.error)})
  if not deleted.rows:
    return error_response_from_code("CUSTOMER_NOT_FOUND", op_log, request_id=ctx.request_id)
  return JSONResponse({"success": True})


@router.get("/customers/{customer_id}/personal-number", summary="Reveal a customer's personnummer", response_model=None)
@with_route_context("customer.personal_number.reveal", require_write=True, uuid_params=CUSTOMER_ID_PARAMS)
async def reveal_personal_number(ctx: RouteContext, customer_id: str) -> Response:
  """The deliberate drill-in behind the mask: the full personnummer of one individual customer. Gated on the write
  role though it only reads (a viewer keeps seeing the mask). The read is logged with the actor, never the value;
  audit_log is written by DB triggers only, so this is a structured application log."""
  op_log = ctx.log.bind(customerId=customer_id)
  found = await select_rows(ctx.session, "customers", {"id": customer_id, "company_id": ctx.company_id}, columns="id, personal_number")
  if found.error is not None:
    op_log.error("customer fetch before personal number reveal failed", error=str(found.error))
    return error_response_from_code("INTERNAL_ERROR", op_log, request_id=ctx.request_id, details={"reason": get_error_message(found.error)})
  if len(found.rows) != 1:
    return error_response_from_code("CUSTOMER_NOT_FOUND", op_log, request_id=ctx.request_id)
  stored = found.rows[0]["personal_number"]
  if not stored:
    return error_response_from_code("CUSTOMER_NO_PERSONAL_NUMBER", op_log, request_id=ctx.request_id)

  try:
    personal_number = reveal_stored_customer_personal_number(stored)
  except PortStub:
    raise
  except Exception as err:
    # The row state the mask renders as '********-????': the specific code, so the UI can ask the user to retype it.
    op_log.error("customer personal_number decrypt failed on reveal", reason=str(err))
    return error_response_from_code("CUSTOMER_PERSONAL_NUMBER_UNREADABLE", op_log, request_id=ctx.request_id)

  # Attributable without being a leak: who revealed which customer, never the number itself.
  op_log.info("customer personal number revealed", userId=str(ctx.user.id))
  return JSONResponse({"data": {"personal_number": personal_number}})


def customer_export_row(c: dict[str, Any]) -> list[Any]:
  """One customer as the export's cells. personal_number holds AES-256-GCM ciphertext: decrypt-and-mask exactly like
  the read surfaces ('********-1234', never the ciphertext, never the full number; a decrypt failure is the
  placeholder mask). org_number gets the same treatment when it IS a personnummer (an enskild firma, or a legacy row
  of another type); the column is the identifier either way, so it is masked, not dropped."""
  if org_number_is_personal_identifier(c.get("org_number")):
    identifier = mask_customer_personal_number(c.get("org_number"))
  else:
    identifier = c["org_number"] if c.get("org_number") is not None else mask_stored_customer_personal_number(c.get("personal_number"))
  return [
    c.get("name"),
    identifier,
    c.get("customer_type"),
    c.get("email"),
    c.get("phone"),
    c.get("address_line1"),
    c.get("address_line2"),
    c.get("postal_code"),
    c.get("city"),
    c.get("country"),
    c.get("vat_number"),
    c.get("default_payment_terms"),
    c.get("notes"),
    c.get("customer_number"),
  ]


def customer_export_columns() -> list[dict[str, Any]]:
  # Headers match the customer importer's detector keywords so files round-trip. Kundnummer is appended, not inserted
  # next to the name: the established column order is what downstream sheets read by position.
  headers = ["Namn", "Org-/personnummer", "Kundtyp", "E-post", "Telefon", "Adress", "Adressrad 2", "Postnummer", "Ort", "Land", "VAT-nummer"]
  return [
    *(xlsx.text_column(h) for h in headers),
    xlsx.integer_column("Betalningsvillkor"),
    xlsx.text_column("Anteckning"),
    xlsx.text_column("Kundnummer"),
  ]


@router.get("/export/customers", summary="Download the customer register", response_model=None)
@with_route_context("customer.export")
async def export_customers(request: Request, ctx: RouteContext) -> Response:
  """xlsx (default) or csv (?format=csv). Read-only: viewers may export."""
  log = ctx.log
  fmt = register.parse_export_format(request.query_params.get("format"))
  try:
    customers = await select_rows(ctx.session, "customers", {"company_id": ctx.company_id}, order="name ASC, id ASC")
    if customers.error is not None:
      raise customers.error
    rows = json_rows(customers)
    built = await register_export(
      ctx,
      sheet={"name": "Kunder", "columns": customer_export_columns(), "rows": rows, "map_row": customer_export_row},
      fmt=fmt,
      slug="kunder",
    )
    log.info("register exported", entity="customers", format=fmt, rowCount=len(rows))
    return export_response(built)
  except Exception as err:
    log.error("customer export failed", error=str(err))  # noqa: TRY400 (the TS's log.error, no traceback)
    return error_response(err, log, request_id=ctx.request_id)


# The merge and exclusion routes register on the same router.
from api.customers import card_action_endpoints  # noqa: F401

__all__ = ["router"]
