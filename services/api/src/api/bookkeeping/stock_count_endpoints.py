"""The year-end stock count routes (ports of src/app/api/bookkeeping/inventory-counts/**/route.ts, bookkeeping.api.13):
the company's inventeringslistor (LIV 1955:257), their signing and the lagerförändring they book. Behind
BOLAGET_COMPANY_IDS. The register is the closing module's (api.closing.stock_count)."""

from typing import Annotated, Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException
from starlette.responses import Response

from api.agent import service as operations
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_value
from api.closing import stock_count
from api.closing.stock_count import (
  BankIdStockCountSchema,
  SaveStockCountSchema,
  SignStockCountSchema,
  StockCountError,
  stock_count_disabled_response,
  stock_count_error_response,
  stock_count_pdf_filename,
)
from api.common.errors import error_response_from_code
from api.common.file_response import file_response
from api.common.route_context import RouteContext, with_route_context
from api.common.switches.stock_count_switch import stock_count_enabled_for
from api.common.validate import ValidationFailed, validate_body, validate_query
from api.common.zod import OMIT, ZodModel, ZString, safe_parse, uuid, zod_output
from api.documents.upload_types import declared_document_type

_INVENTORY_COUNTS = "/bookkeeping/inventory-counts"


def _data(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse({"data": pg_value(data)}, status_code=status_code)


def _off(ctx: RouteContext) -> Response | None:
  return None if stock_count_enabled_for(str(ctx.company_id)) else stock_count_disabled_response(ctx.log, ctx.request_id)


def _refusal(err: StockCountError, ctx: RouteContext) -> Response:
  return stock_count_error_response(err, ctx.log, ctx.request_id)


class StockCountListQuerySchema(ZodModel):
  fiscal_period_id: Annotated[ZString, uuid()] = OMIT


@router.get(_INVENTORY_COUNTS, summary="The company's year-end stock counts, newest first", response_model=None)
@with_route_context("bookkeeping.inventory-counts.list")
async def list_stock_counts(request: Request, ctx: RouteContext) -> Response:
  """Optionally for one fiscal year (?fiscal_period_id=), with their totals."""
  if off := _off(ctx):
    return off
  try:
    query = validate_query(request.query_params, StockCountListQuerySchema, log=ctx.log, operation="bookkeeping.inventory-counts.list")
  except ValidationFailed as e:
    return e.response
  return _data({"counts": await stock_count.list_stock_counts(ctx.session, ctx.company_id, fiscal_period_id=query.fiscal_period_id)})


@router.post(_INVENTORY_COUNTS, summary="A new draft count with its rows", status_code=201, response_model=None)
@with_route_context("bookkeeping.inventory-counts.create", require_write=True)
async def create_stock_count(request: Request, ctx: RouteContext) -> Response:
  if off := _off(ctx):
    return off
  try:
    body = await validate_body(request, SaveStockCountSchema, log=ctx.log, operation="bookkeeping.inventory-counts.create")
  except ValidationFailed as e:
    return e.response
  try:
    return _data(await stock_count.create_stock_count(ctx.session, ctx.company_id, ctx.user.id, zod_output(body)), 201)
  except StockCountError as err:
    return _refusal(err, ctx)


@router.get(f"{_INVENTORY_COUNTS}/{{count_id}}", summary="One count with its rows and totals", response_model=None)
@with_route_context("bookkeeping.inventory-counts.get")
async def get_stock_count(ctx: RouteContext, count_id: str) -> Response:
  """In step with its BankID signing; a signed count also answers the lagerförändring booking it would make (counted
  against the ledger)."""
  if off := _off(ctx):
    return off
  try:
    count = await stock_count.get_stock_count(ctx.session, ctx.company_id, ctx.user.id, count_id)
    signed = count["status"] == "signed"
    booking = await stock_count.preview_stock_count_booking(ctx.session, ctx.company_id, count_id, record=count) if signed else None
  except StockCountError as err:
    return _refusal(err, ctx)
  return _data({"count": count, "booking": booking})


@router.put(f"{_INVENTORY_COUNTS}/{{count_id}}", summary="Change a draft count (its rows are replaced)", response_model=None)
@with_route_context("bookkeeping.inventory-counts.update", require_write=True)
async def update_stock_count(request: Request, ctx: RouteContext, count_id: str) -> Response:
  if off := _off(ctx):
    return off
  try:
    body = await validate_body(request, SaveStockCountSchema, log=ctx.log, operation="bookkeeping.inventory-counts.update")
  except ValidationFailed as e:
    return e.response
  try:
    return _data(await stock_count.update_stock_count(ctx.session, ctx.company_id, count_id, zod_output(body)))
  except StockCountError as err:
    return _refusal(err, ctx)


@router.delete(f"{_INVENTORY_COUNTS}/{{count_id}}", summary="Delete a draft count; a signed count is kept", response_model=None)
@with_route_context("bookkeeping.inventory-counts.delete", require_write=True)
async def delete_stock_count(ctx: RouteContext, count_id: str) -> Response:
  if off := _off(ctx):
    return off
  try:
    await stock_count.delete_stock_count(ctx.session, ctx.company_id, count_id)
  except StockCountError as err:
    return _refusal(err, ctx)
  return _data({"id": count_id, "deleted": True})


def _form_value(form: FormData, name: str) -> Any:
  """FormData.get: the first value of a repeated field, null when absent."""
  values = form.getlist(name)
  return values[0] if values else None


async def _multipart(request: Request) -> FormData | None:
  """`request.formData()`, None where it throws: a body that is not a form, or a broken one."""
  content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
  if content_type not in ("multipart/form-data", "application/x-www-form-urlencoded"):
    return None
  try:
    return await request.form()
  except HTTPException:
    return None


@router.post(f"{_INVENTORY_COUNTS}/{{count_id}}/sign", summary="Mark a count signed by hand", response_model=None)
@with_route_context("bookkeeping.inventory-counts.sign", require_write=True)
async def sign_stock_count(request: Request, ctx: RouteContext, count_id: str) -> Response:
  """Signed "på heder och samvete" (LIV 2 §) on paper. multipart/form-data: `signer_name`, `signed_on` (YYYY-MM-DD) and
  optionally the scanned list as `file`."""
  if off := _off(ctx):
    return off
  form = await _multipart(request)
  if form is None:
    # Not a multipart body: the caller's mistake, answered as such.
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"reason": "multipart form expected"})
  parsed = safe_parse(SignStockCountSchema, {"signer_name": _form_value(form, "signer_name"), "signed_on": _form_value(form, "signed_on")})
  if not parsed.success:
    issues = [{"field": ".".join(str(p) for p in i.path), "message": i.message} for i in parsed.error.issues]
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details={"issues": issues})
  upload = _form_value(form, "file")
  file = None
  if isinstance(upload, UploadFile) and (content := await upload.read()):
    name = upload.filename or ""
    file = {"name": name, "buffer": content, "type": declared_document_type({"name": name, "type": upload.content_type or ""})}
  try:
    count = await stock_count.sign_stock_count_manually(
      ctx.session, ctx.company_id, ctx.user.id, count_id, {"signer_name": parsed.data.signer_name, "signed_on": parsed.data.signed_on, "file": file}
    )
  except StockCountError as err:
    return _refusal(err, ctx)
  return _data(count)


@router.post(f"{_INVENTORY_COUNTS}/{{count_id}}/bankid", summary="Send a count for BankID signing", status_code=201, response_model=None)
@with_route_context("bookkeeping.inventory-counts.bankid", require_write=True)
async def request_stock_count_bankid(request: Request, ctx: RouteContext, count_id: str) -> Response:
  """Signed "på heder och samvete" (LIV 2 §), where BankID signing is open for the company (SIGNING_ENABLED and the plan). The
  PDF is archived and the member asking is the signer; the answer carries their link when no mail went out. The count is
  frozen while the request runs and signed when it completes."""
  if off := _off(ctx):
    return off
  try:
    body = await validate_body(request, BankIdStockCountSchema, log=ctx.log, operation="bookkeeping.inventory-counts.bankid")
  except ValidationFailed as e:
    return e.response
  try:
    outcome = await stock_count.request_stock_count_bankid_signature(
      OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=ctx.log),
      count_id,
      {"signer_name": body.signer_name, "email": body.email},
    )
  except StockCountError as err:
    return _refusal(err, ctx)
  if not outcome.ok:
    return operations.session_failure_response(outcome, ctx.log, ctx.request_id)
  if outcome.dry_run:
    return _data(outcome.preview)
  return _data(outcome.data, 201)


@router.post(f"{_INVENTORY_COUNTS}/{{count_id}}/book", summary="Book the lagerförändring of a signed count", response_model=None)
@with_route_context("bookkeeping.inventory-counts.book", require_write=True)
async def book_stock_count(ctx: RouteContext, count_id: str) -> Response:
  """On balansdagen (counted value against the 14xx balances, against 49xx), once per fiscal year. A closed or locked
  year refuses with the engine's own error."""
  if off := _off(ctx):
    return off
  try:
    result = await stock_count.book_stock_count(ctx.session, ctx.company_id, ctx.user.id, count_id)
  except StockCountError as err:
    return _refusal(err, ctx)
  entry = result["entry"] or {}
  return _data(
    {
      "count": result["count"],
      "adjustments": result["preview"]["adjustments"],
      "journal_entry_id": entry.get("id"),
      "voucher_series": entry.get("voucher_series"),
      "voucher_number": entry.get("voucher_number"),
    }
  )


@router.get(f"{_INVENTORY_COUNTS}/{{count_id}}/pdf", summary="The inventeringslista as a PDF", response_model=None)
@with_route_context("bookkeeping.inventory-counts.pdf")
async def stock_count_pdf(ctx: RouteContext, count_id: str) -> Response:
  """With the "på heder och samvete" statement, to print and sign by hand (a signed count prints who signed and
  when)."""
  if off := _off(ctx):
    return off
  try:
    count = await stock_count.get_stock_count(ctx.session, ctx.company_id, ctx.user.id, count_id)
    pdf = await stock_count.render_stock_count_pdf_for(ctx.session, ctx.company_id, count)
  except StockCountError as err:
    return _refusal(err, ctx)
  return file_response(pdf, filename=stock_count_pdf_filename(count["balance_date"]), content_type="application/pdf")
