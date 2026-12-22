"""Supplier register routes (ports of src/app/api/suppliers/** and src/app/api/export/suppliers, parties.api.01):

  GET    /suppliers              the roster: the company's suppliers that are not archived, by name
  POST   /suppliers              create a supplier
  GET    /suppliers/{id}         one supplier with its invoice stats per currency
  PUT    /suppliers/{id}         update (the fields the body carries)
  DELETE /suppliers/{id}         delete a supplier without supplier invoices
  GET    /export/suppliers       the register as xlsx (default) or csv (?format=csv)

supabase-js leaves undefined keys out of the JSON body, so an insert or update writes only the fields the request
carried; the ports do the same.
"""

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.api_schemas.parties import CreateSupplierSchema, UpdateSupplierSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import zod_output
from api.events.bus import event_bus
from api.events.types import SupplierCreated, event
from api.money import round_ore
from api.parties.exports import export_response, register_export
from api.parties.rows import attempt, insert_returning, json_rows, select_rows, sqlstate, update_returning
from api.reports import service as xlsx
from api.sie import service as register

router = APIRouter(tags=["suppliers"])

# The body fields the create and update write, in the TS's insert order.
_FIELDS = (
  "name",
  "supplier_type",
  "email",
  "phone",
  "address_line1",
  "address_line2",
  "postal_code",
  "city",
  "country",
  "org_number",
  "vat_number",
  "bankgiro",
  "plusgiro",
  "bank_account",
  "iban",
  "bic",
  "clearing_number",
  "account_number",
  "default_expense_account",
  "default_payment_terms",
  "default_currency",
  "notes",
)


def _org_details(body: dict[str, Any]) -> dict[str, Any]:
  return {"orgNumber": body["org_number"]} if "org_number" in body else {}


@router.get("/suppliers", summary="List the supplier roster", response_model=None)
@with_route_context("supplier.list")
async def list_suppliers(ctx: RouteContext) -> Response:
  """Archived rows (soft-deleted via the v1 API: archived_at + is_active=false) stay in the table for BFL retention but
  are not part of the roster; the same canonical filter as the v1 list route."""
  result = await select_rows(ctx.session, "suppliers", {"company_id": ctx.company_id, "archived_at": None}, order="name ASC")
  if result.error is not None:
    ctx.log.error("supplier list failed", error=str(result.error))
    return error_response(result.error, ctx.log, request_id=ctx.request_id)
  return JSONResponse({"data": json_rows(result)})


@router.post("/suppliers", summary="Create a supplier", response_model=None)
@with_route_context("supplier.create", require_write=True)
async def create_supplier(request: Request, ctx: RouteContext) -> Response:
  log = ctx.log
  try:
    body = zod_output(await validate_body(request, CreateSupplierSchema, log=log, operation="supplier.create"))
  except ValidationFailed as failed:
    return failed.response

  values: dict[str, Any] = {"user_id": ctx.user.id, "company_id": ctx.company_id, **{key: body[key] for key in _FIELDS if key in body}}
  values["country"] = body["country"] if body.get("country") is not None else "SE"
  # ?? not ||: 0 days (betalning direkt) is a value, not a missing one (#2070).
  values["default_payment_terms"] = body["default_payment_terms"] if body.get("default_payment_terms") is not None else 30
  values["default_currency"] = body.get("default_currency") or "SEK"

  inserted = await insert_returning(ctx.session, "suppliers", values)
  if inserted.error is not None:
    if sqlstate(inserted.error) == "23505":
      return error_response_from_code("SUPPLIER_DUPLICATE_ORG_NUMBER", log, request_id=ctx.request_id, details=_org_details(body))
    log.error("supplier insert failed", error=str(inserted.error))
    return error_response_from_code("SUPPLIER_CREATE_FAILED", log, request_id=ctx.request_id, details={"reason": get_error_message(inserted.error)})
  data = json_rows(inserted)[0]

  await event_bus.emit(event(SupplierCreated(supplier=data, company_id=str(ctx.company_id), user_id=str(ctx.user.id))), session=ctx.session)
  return JSONResponse({"data": data})


def _amount(value: Any) -> Decimal:
  """`Number(x) || 0` on a numeric column: the column's Decimal, 0 for NULL."""
  if value is None:
    return Decimal(0)
  return value if isinstance(value, Decimal) else Decimal(str(value))


def supplier_stats(invoices: list[dict[str, Any]]) -> dict[str, Any]:
  """invoice_count and, per currency, the outstanding and paid totals. Amounts are in each invoice's own currency, so a
  single sum across a mixed-currency supplier would be meaningless. Summed as Decimal (the numeric columns' own
  values) and rounded with roundOre (api.money.round_ore, on the sum's shortest digits); the TS summed doubles, which
  for the columns' two-decimal amounts rounds to the same öre (tests/parity/parties/test_parity_supplier_stats.py)."""
  per_currency: dict[str, dict[str, Decimal]] = {}
  for inv in invoices:
    currency = inv.get("currency") or "SEK"
    row = per_currency.setdefault(currency, {"total_outstanding": Decimal(0), "total_paid": Decimal(0)})
    if inv.get("status") not in ("paid", "credited"):
      row["total_outstanding"] += _amount(inv.get("remaining_amount"))
    row["total_paid"] += _amount(inv.get("paid_amount"))
  by_currency = [
    {"currency": currency, "total_outstanding": float(round_ore(row["total_outstanding"])), "total_paid": float(round_ore(row["total_paid"]))}
    for currency, row in per_currency.items()
  ]
  by_currency.sort(key=lambda r: r["currency"])
  return {"invoice_count": len(invoices), "by_currency": by_currency}


@router.get("/suppliers/{supplier_id}", summary="Get one supplier with invoice stats", response_model=None)
@with_route_context("supplier.get")
async def get_supplier(ctx: RouteContext, supplier_id: str) -> Response:
  op_log = ctx.log.bind(supplierId=supplier_id)
  found = await select_rows(ctx.session, "suppliers", {"id": supplier_id, "company_id": ctx.company_id})
  if found.error is not None or len(found.rows) != 1:
    return error_response_from_code("SUPPLIER_NOT_FOUND", op_log, request_id=ctx.request_id)
  supplier = json_rows(found)[0]

  invoices = await select_rows(
    ctx.session,
    "supplier_invoices",
    {"supplier_id": supplier_id, "company_id": ctx.company_id},
    columns="status, total, remaining_amount, paid_amount, currency",
  )
  # The error was not read: no rows count as none.
  stats = supplier_stats([dict(r) for r in invoices.rows] if invoices.error is None else [])
  return JSONResponse({"data": {**supplier, "stats": stats}})


@router.put("/suppliers/{supplier_id}", summary="Update a supplier", response_model=None)
@with_route_context("supplier.update", require_write=True)
async def update_supplier(request: Request, ctx: RouteContext, supplier_id: str) -> Response:
  op_log = ctx.log.bind(supplierId=supplier_id)
  try:
    body = zod_output(await validate_body(request, UpdateSupplierSchema, log=op_log, operation="supplier.update"))
  except ValidationFailed as failed:
    return failed.response

  update_data = {key: body[key] for key in _FIELDS if key in body}
  updated = await update_returning(ctx.session, "suppliers", update_data, {"id": supplier_id, "company_id": ctx.company_id})
  if updated.error is not None:
    if sqlstate(updated.error) == "23505":
      return error_response_from_code("SUPPLIER_DUPLICATE_ORG_NUMBER", op_log, request_id=ctx.request_id, details=_org_details(body))
    op_log.error("supplier update failed", error=str(updated.error))
    return error_response_from_code("SUPPLIER_UPDATE_FAILED", op_log, request_id=ctx.request_id, details={"reason": get_error_message(updated.error)})
  if len(updated.rows) != 1:
    # .single() on zero rows is PostgREST's PGRST116, which this route did not tell apart from a failed update.
    error = {"code": "PGRST116", "message": "JSON object requested, multiple (or no) rows returned"}
    op_log.error("supplier update failed", error=error["message"])
    return error_response_from_code("SUPPLIER_UPDATE_FAILED", op_log, request_id=ctx.request_id, details={"reason": get_error_message(error)})
  return JSONResponse({"data": json_rows(updated)[0]})


@router.delete("/suppliers/{supplier_id}", summary="Delete a supplier without invoices", response_model=None)
@with_route_context("supplier.delete", require_write=True)
async def delete_supplier(ctx: RouteContext, supplier_id: str) -> Response:
  op_log = ctx.log.bind(supplierId=supplier_id)

  usage = await attempt(
    ctx.session,
    "SELECT count(*) AS n FROM supplier_invoices WHERE supplier_id = CAST(CAST(:s AS text) AS uuid) AND company_id = :c",
    {"s": supplier_id, "c": ctx.company_id},
  )
  # A failed count was read as no count.
  count = int(usage.rows[0]["n"]) if usage.error is None else 0
  if count > 0:
    return error_response_from_code("SUPPLIER_DELETE_FAILED", op_log, request_id=ctx.request_id, details={"reason": "has_invoices", "invoiceCount": count})

  deleted = await attempt(
    ctx.session,
    "DELETE FROM suppliers WHERE id = CAST(CAST(:s AS text) AS uuid) AND company_id = :c RETURNING id",
    {"s": supplier_id, "c": ctx.company_id},
  )
  if deleted.error is not None:
    op_log.error("supplier delete failed", error=str(deleted.error))
    return error_response_from_code("SUPPLIER_DELETE_FAILED", op_log, request_id=ctx.request_id, details={"reason": get_error_message(deleted.error)})
  if not deleted.rows:
    return error_response_from_code("SUPPLIER_NOT_FOUND", op_log, request_id=ctx.request_id)
  return JSONResponse({"success": True})


def supplier_export_row(s: dict[str, Any]) -> list[Any]:
  return [
    s.get("name"),
    s.get("org_number"),
    s.get("supplier_type"),
    s.get("email"),
    s.get("phone"),
    s.get("address_line1"),
    s.get("address_line2"),
    s.get("postal_code"),
    s.get("city"),
    s.get("country"),
    s.get("vat_number"),
    s.get("bankgiro"),
    s.get("plusgiro"),
    s.get("bank_account"),
    s.get("iban"),
    s.get("bic"),
    s.get("default_payment_terms"),
    s.get("default_currency"),
    s.get("notes"),
  ]


def supplier_export_columns() -> list[dict[str, Any]]:
  # Headers match the supplier importer's detector keywords so files round-trip.
  text_headers_1 = ["Namn", "Org-/personnummer", "Leverantörstyp", "E-post", "Telefon", "Adress", "Adressrad 2", "Postnummer", "Ort", "Land"]
  text_headers_2 = ["VAT-nummer", "Bankgiro", "Plusgiro", "Bankkonto", "IBAN", "BIC"]
  return [
    *(xlsx.text_column(h) for h in text_headers_1),
    *(xlsx.text_column(h) for h in text_headers_2),
    xlsx.integer_column("Betalningsvillkor"),
    xlsx.text_column("Valuta"),
    xlsx.text_column("Anteckning"),
  ]


@router.get("/export/suppliers", summary="Download the supplier register", response_model=None)
@with_route_context("supplier.export")
async def export_suppliers(request: Request, ctx: RouteContext) -> Response:
  """xlsx (default) or csv (?format=csv). Read-only: viewers may export."""
  log = ctx.log
  fmt = register.parse_export_format(request.query_params.get("format"))
  try:
    suppliers = await select_rows(ctx.session, "suppliers", {"company_id": ctx.company_id}, order="name ASC, id ASC")
    if suppliers.error is not None:
      raise suppliers.error
    rows = json_rows(suppliers)
    built = await register_export(
      ctx,
      sheet={"name": "Leverantörer", "columns": supplier_export_columns(), "rows": rows, "map_row": supplier_export_row},
      fmt=fmt,
      slug="leverantorer",
    )
    log.info("register exported", entity="suppliers", format=fmt, rowCount=len(rows))
    return export_response(built)
  except Exception as err:
    log.error("supplier export failed", error=str(err))  # noqa: TRY400 (the TS's log.error, no traceback)
    return error_response(err, log, request_id=ctx.request_id)
