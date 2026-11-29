# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""The invoice collection routes (src/app/api/invoices/route.ts, invoicing.api.02), registered on the invoices router:

  GET  /invoices   the company's invoices (newest first) with the invoice-register coverage disclosure
  POST /invoices   create an invoice, proforma, delivery note or quote; or, with credited_invoice_id, a credit note

The embedded customer's personnummer is masked on every response (maskEmbeddedCustomer).
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.bookkeeping.rows import pg_error_code, pg_row
from api.common.api_schemas.invoices import CreateCreditNoteSchema, CreateInvoiceSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.js_json import json_parse
from api.common.js_regex import js_re
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import ZodValidationError, parse, zod_output
from api.customers.protect_personal_number import mask_embedded_customer
from api.documents.js_number import js_parse_int
from api.events.bus import event_bus
from api.events.types import InvoiceCreated, event
from api.invoices import build_invoice_write, payee
from api.invoices.build_credit_note import build_credit_note_fields, build_credit_note_item, credit_note_number, credit_note_original_reference
from api.invoices.drafts import insert_invoice_items
from api.invoices.endpoints import router
from api.invoices.insert_row import insert_returning
from api.invoices.numbering import ensure_invoice_number, generate_delivery_note_number, generate_quote_number
from api.invoices.register_coverage import NO_INVOICE_REGISTER_COVERAGE, fetch_invoice_register_coverage
from api.invoices.rows import CUSTOMER_JSON, ITEMS_JSON, select_invoice_with_customer_and_items, select_one
from api.money import to_double
from api.parties.rpc import RpcError

_SALES_ORDER_ID = js_re(r"^[0-9a-f-]{36}$", "i")


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


def _today() -> str:
  return datetime.now(UTC).date().isoformat()


def _now() -> datetime:
  return datetime.now(UTC)


# ── GET /invoices ───────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/invoices", summary="List invoices", response_model=None)
@with_route_context("invoice.list")
async def list_invoices(request: Request, ctx: RouteContext) -> Response:
  params = request.query_params
  status = params.get("status")
  # parseInt semantics; a NaN or negative window is the error PostgREST answered .range() with.
  limit = js_parse_int(params.get("limit") or "50")
  offset = js_parse_int(params.get("offset") or "0")

  filters = ["i.company_id = CAST(:c AS uuid)"]
  values: dict[str, Any] = {"c": str(ctx.company_id), "limit": limit, "offset": offset}
  if status:
    filters.append("i.status = :status")
    values["status"] = status
  # Kundorder detail: the invoices created from one order.
  sales_order_id = params.get("sales_order_id")
  if sales_order_id and _SALES_ORDER_ID.search(sales_order_id):
    filters.append("i.sales_order_id = CAST(:so AS uuid)")
    values["so"] = sales_order_id
  where = " AND ".join(filters)

  try:
    if limit is None or offset is None or limit < 0 or offset < 0:
      raise ValueError(f"invalid range: offset={params.get('offset')} limit={params.get('limit')}")
    async with ctx.session.begin_nested():
      rows = (
        (
          await ctx.session.execute(
            text(f"""
              SELECT i.*, {CUSTOMER_JSON} AS customer FROM invoices i WHERE {where}
              ORDER BY i.invoice_date DESC, i.id DESC LIMIT :limit OFFSET :offset
            """),
            values,
          )
        )
        .mappings()
        .all()
      )
      count = (await ctx.session.execute(text(f"SELECT count(*) FROM invoices i WHERE {where}"), values)).scalar_one()
  except (DBAPIError, ValueError) as e:
    ctx.log.error("failed to list invoices", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)

  # Coverage disclosure: the register only holds invoices created in Accounted. Non-fatal: a failed lookup degrades
  # to "no marker", never to a failed list.
  try:
    coverage = await fetch_invoice_register_coverage(ctx.session, ctx.company_id)
  except Exception:
    coverage = NO_INVOICE_REGISTER_COVERAGE

  # Mask the embedded customer's personnummer: the customers(*) join carries the stored ciphertext.
  return _json({"data": [mask_embedded_customer(pg_row(r)) for r in rows], "count": count, "invoice_register_coverage": coverage})


# ── POST /invoices ──────────────────────────────────────────────────────────────────────────────────────────────


def _validation_failed(e: ZodValidationError) -> JSONResponse:
  return JSONResponse(
    {
      "error": "Validation failed",
      "type": "validation_error",
      "errors": [{"field": ".".join(str(p) for p in i.path), "message": i.message, "code": i.code} for i in e.issues],
    },
    status_code=400,
  )


async def _select_complete(ctx: RouteContext, invoice_id: str, extra: str = "") -> dict[str, Any] | None:
  return await select_one(
    ctx.session,
    f"SELECT i.*, {CUSTOMER_JSON} AS customer, {ITEMS_JSON} AS items FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid){extra}",
    {"id": invoice_id, "c": str(ctx.company_id)},
  )


@router.post("/invoices", summary="Create an invoice or a credit note", response_model=None)
@with_route_context("invoice.create", require_write=True)
async def create_invoice(request: Request, ctx: RouteContext) -> Response:
  try:
    raw_body = json_parse(await request.body())
  except (ValueError, RecursionError):
    ctx.log.warning("invalid json body", kind="json")
    return JSONResponse({"error": "Invalid JSON in request body", "type": "validation_error"}, status_code=400)

  if isinstance(raw_body, dict) and "credited_invoice_id" in raw_body:
    try:
      credit_input = zod_output(parse(CreateCreditNoteSchema, raw_body))
    except ZodValidationError as e:
      ctx.log.warning("credit note validation failed", issueCount=len(e.issues))
      return _validation_failed(e)
    return await _create_credit_note(ctx, credit_input)

  try:
    invoice_input = zod_output(parse(CreateInvoiceSchema, raw_body))
  except ZodValidationError as e:
    ctx.log.warning("invoice validation failed", issueCount=len(e.issues))
    return _validation_failed(e)
  document_type = invoice_input.get("document_type") or "invoice"

  try:
    async with ctx.session.begin_nested():
      customer = await select_one(
        ctx.session,
        "SELECT * FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": invoice_input["customer_id"], "c": str(ctx.company_id)},
      )
  except DBAPIError:
    customer = None
  if customer is None:
    return error_response_from_code("INVOICE_CUSTOMER_NOT_FOUND", ctx.log, request_id=ctx.request_id, details={"customerId": invoice_input["customer_id"]})

  # Which bank account the customer pays to (null = the per-currency default), validated against the company's payee
  # accounts; the payee fields are frozen on the row and refreshed again at issue.
  payee_choice = await payee.resolve_invoice_payee_choice(ctx.session, ctx.company_id, invoice_input["currency"], invoice_input.get("payment_cash_account_id"))
  if not payee_choice.ok:
    return error_response_from_code(payee_choice.code or "INVOICE_PAYEE_ACCOUNT_INVALID", ctx.log, request_id=ctx.request_id, details=payee_choice.details)

  # Shared validation + computation, identical to the PATCH (draft edit) path.
  build = await build_invoice_write.build_invoice_write_data(
    ctx.session, company_id=ctx.company_id, customer=customer, document_type=document_type, input_=invoice_input
  )
  if not build.ok:
    if build.db_error is not None:
      ctx.log.error("invoice write build failed on a DB lookup", error=repr(build.db_error))
      return error_response(build.db_error, ctx.log, request_id=ctx.request_id)
    return error_response_from_code(build.code or "INVOICE_CREATE_INSERT_FAILED", ctx.log, request_id=ctx.request_id, details=build.details)

  # Delivery notes and quotes are numbered at insert from their own series (ignoring save_as_draft): neither is a
  # faktura, so no F-number is at stake. Invoices/proformas get their F-number below or at finalize.
  invoice_number: str | None = None
  if document_type == "delivery_note":
    try:
      invoice_number = await generate_delivery_note_number(ctx.session, ctx.company_id)
    except RpcError:
      invoice_number = None
  elif document_type == "quote":
    try:
      invoice_number = await generate_quote_number(ctx.session, ctx.company_id)
    except RpcError as e:
      ctx.log.error("quote number allocation failed", error=repr(e))
      return error_response_from_code("INVOICE_CREATE_NUMBER_ASSIGN_FAILED", ctx.log, request_id=ctx.request_id)

  fields = payee_choice.fields or {}
  try:
    async with ctx.session.begin_nested():
      invoice = await insert_returning(
        ctx.session,
        "invoices",
        {
          "user_id": str(ctx.user.id),
          "company_id": str(ctx.company_id),
          "invoice_number": invoice_number,
          **build.invoice_fields,
          "payment_cash_account_id": fields.get("payment_cash_account_id"),
          "payment_details": fields.get("payment_details"),
        },
      )
  except DBAPIError as e:
    ctx.log.error("invoice insert failed", error=repr(e))
    return error_response_from_code(
      "INVOICE_CREATE_INSERT_FAILED", ctx.log, request_id=ctx.request_id, details={"pgCode": pg_error_code(e), "pgMessage": get_error_message(e)}
    )
  invoice_id = invoice["id"]

  try:
    async with ctx.session.begin_nested():
      await insert_invoice_items(ctx.session, invoice_id, build.items)
  except DBAPIError as e:
    # Roll back the invoice insert; otherwise the row is orphaned.
    try:
      async with ctx.session.begin_nested():
        await ctx.session.execute(text("DELETE FROM invoices WHERE id = CAST(:id AS uuid)"), {"id": invoice_id})
    except DBAPIError:
      pass
    ctx.log.error("invoice items insert failed; rolled back invoice", error=repr(e), invoiceId=invoice_id)
    return error_response_from_code(
      "INVOICE_CREATE_ITEMS_FAILED", ctx.log, request_id=ctx.request_id, details={"pgCode": pg_error_code(e), "pgMessage": get_error_message(e)}
    )

  # Allocate the F-series number on save unless the caller asked for an unnumbered draft (save_as_draft defers it to
  # POST /invoices/{id}/finalize so the draft can be hard-deleted with no gap, ML 17 kap 24§).
  if not invoice_input.get("save_as_draft") and document_type in ("invoice", "proforma"):
    try:
      await ensure_invoice_number(ctx.session, ctx.company_id, invoice)
    except Exception as err:
      # Soft-cancel rather than hard-delete: a number the sequence already spent stays on a retained row (ML 17 kap
      # 24§). Only a draft may be cancelled, as in the DELETE handler.
      try:
        async with ctx.session.begin_nested():
          latest = await select_one(ctx.session, "SELECT invoice_number FROM invoices WHERE id = CAST(:id AS uuid)", {"id": invoice_id})
      except DBAPIError:
        latest = None
      allocated = (latest or {}).get("invoice_number")
      try:
        async with ctx.session.begin_nested():
          await ctx.session.execute(
            text("""
              UPDATE invoices SET status = 'cancelled', updated_at = :now
              WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'draft'
            """),
            {"now": _now(), "id": invoice_id, "c": str(ctx.company_id)},
          )
      except DBAPIError as cancel_err:
        ctx.log.error(
          "invoice number allocation failed AND rollback-cancel failed; row may be orphaned",
          error=repr(cancel_err),
          invoiceId=invoice_id,
          allocatedNumber=allocated,
          originalError=str(err),
        )
      else:
        ctx.log.error("invoice number allocation failed; invoice soft-cancelled", error=repr(err), invoiceId=invoice_id, allocatedNumber=allocated)
      return error_response_from_code("INVOICE_CREATE_NUMBER_ASSIGN_FAILED", ctx.log, request_id=ctx.request_id)

  try:
    async with ctx.session.begin_nested():
      complete = await select_invoice_with_customer_and_items(ctx.session, invoice_id)
  except DBAPIError:
    complete = None

  # Only real, issued invoices emit: an unnumbered draft's invoice.created fires at finalize.
  if complete and document_type == "invoice" and not invoice_input.get("save_as_draft"):
    await event_bus.emit(event(InvoiceCreated(invoice=complete, company_id=str(ctx.company_id), user_id=str(ctx.user.id))), session=ctx.session)

  # Non-blocking VAT-treatment warnings ride next to the row (absent when there are none).
  body: dict[str, Any] = {"data": mask_embedded_customer(complete)}
  if build.warnings:
    body["warnings"] = build.warnings
  return _json(body)


async def _create_credit_note(ctx: RouteContext, input_: dict[str, Any]) -> Response:
  credited_id = input_["credited_invoice_id"]
  try:
    async with ctx.session.begin_nested():
      original = await select_one(
        ctx.session,
        f"SELECT i.*, {ITEMS_JSON} AS items FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid)",
        {"id": credited_id, "c": str(ctx.company_id)},
      )
  except DBAPIError:
    original = None
  if original is None:
    return error_response_from_code("INVOICE_CREDIT_ORIGINAL_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  if original.get("document_type") and original["document_type"] != "invoice":
    return error_response_from_code("INVOICE_CREDIT_NOT_INVOICE", ctx.log, request_id=ctx.request_id, details={"documentType": original["document_type"]})

  if original["status"] == "credited":
    return error_response_from_code("INVOICE_CREDIT_ALREADY_CREDITED", ctx.log, request_id=ctx.request_id)

  # 'partially_paid' is a known gap, not a rule: issue_credit_note flips the original to 'credited' with the same
  # three-status compare-and-set AFTER the reversing verifikat is posted, so widening only this door would strand an
  # immutable voucher (DECISIONS.md lists the six sites). 'draft' and 'cancelled' are refused either way.
  if original["status"] not in ("sent", "paid", "overdue"):
    return error_response_from_code("INVOICE_CREDIT_NOT_SENT", ctx.log, request_id=ctx.request_id, details={"currentStatus": original["status"]})

  # A refused ROT/RUT share booked onto the customer (rot_rut_reclaim) moved kronor from 1513 to 1510 after issue;
  # reverse the reclaim voucher first.
  reclaimed = original.get("deduction_reclaimed_total")
  if to_double(reclaimed or 0) > 0:
    return error_response_from_code("INVOICE_CREDIT_ROT_RUT_RECLAIMED", ctx.log, request_id=ctx.request_id, details={"deduction_reclaimed_total": reclaimed})

  # Self-billed originals carry their number in external_invoice_number (#1820); refuse rather than mint 'KR-null'.
  original_ref = credit_note_original_reference(original)
  if not original_ref:
    return error_response_from_code("INVOICE_CREDIT_NO_NUMBER", ctx.log, request_id=ctx.request_id)

  existing_sql = (
    f"SELECT i.*, {CUSTOMER_JSON} AS customer, {ITEMS_JSON} AS items FROM invoices i"
    + " WHERE i.credited_invoice_id = CAST(:o AS uuid) AND i.company_id = CAST(:c AS uuid) AND i.creation_complete = true"
  )
  existing_params = {"o": credited_id, "c": str(ctx.company_id)}

  # Returning the existing credit note makes the action idempotent. A cancelled, unissued draft is reopened so the
  # deterministic KR number can be reused.
  try:
    async with ctx.session.begin_nested():
      existing_rows = (await ctx.session.execute(text(existing_sql), existing_params)).mappings().all()
  except DBAPIError as e:
    ctx.log.error("failed to check for an existing credit note", error=repr(e))
    return error_response(e, ctx.log, request_id=ctx.request_id)
  if len(existing_rows) > 1:
    # .maybeSingle() on several rows is PostgREST's PGRST116.
    return error_response(RuntimeError("JSON object requested, multiple (or no) rows returned"), ctx.log, request_id=ctx.request_id)
  if existing_rows:
    existing = pg_row(existing_rows[0])
    if existing["status"] == "cancelled" and not existing.get("journal_entry_id"):
      today = _today()
      try:
        async with ctx.session.begin_nested():
          await ctx.session.execute(
            text("""
              UPDATE invoices SET status = 'draft', invoice_date = CAST(:d AS date), due_date = CAST(:d AS date), notes = :notes, updated_at = :now
              WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND status = 'cancelled'
            """),
            {"d": today, "notes": input_.get("reason") or f"Krediterar faktura {original_ref}", "now": _now(), "id": existing["id"], "c": str(ctx.company_id)},
          )
      except DBAPIError as e:
        ctx.log.error("failed to reopen cancelled credit note draft", error=repr(e))
        return error_response(e, ctx.log, request_id=ctx.request_id)
      try:
        async with ctx.session.begin_nested():
          reopened = await _select_complete(ctx, existing["id"])
      except DBAPIError as e:
        return error_response(e, ctx.log, request_id=ctx.request_id)
      if reopened is None:
        return error_response(RuntimeError("Credit note draft not found"), ctx.log, request_id=ctx.request_id)
      return _json({"data": mask_embedded_customer(reopened)})
    return _json({"data": mask_embedded_customer(existing)})

  try:
    async with ctx.session.begin_nested():
      credit_note = await insert_returning(
        ctx.session,
        "invoices",
        {
          "user_id": str(ctx.user.id),
          "company_id": str(ctx.company_id),
          "invoice_number": credit_note_number(original_ref),
          **build_credit_note_fields(original, original_reference=original_ref, reason=input_.get("reason"), today=_today()),
          "status": "draft",
          "creation_complete": False,
        },
      )
  except DBAPIError as e:
    if pg_error_code(e) == "23505":
      try:
        async with ctx.session.begin_nested():
          raced = await select_one(ctx.session, existing_sql, existing_params)
      except DBAPIError:
        raced = None
      if raced:
        return _json({"data": mask_embedded_customer(raced)})
    ctx.log.error("credit note insert failed", error=repr(e))
    return error_response_from_code(
      "INVOICE_CREATE_INSERT_FAILED", ctx.log, request_id=ctx.request_id, details={"pgCode": pg_error_code(e), "pgMessage": get_error_message(e)}
    )
  credit_note_id = credit_note["id"]

  items = [build_credit_note_item(credit_note_id, item) for item in original.get("items") or []]
  try:
    async with ctx.session.begin_nested():
      await insert_invoice_items(ctx.session, credit_note_id, items)
  except DBAPIError as e:
    try:
      async with ctx.session.begin_nested():
        await ctx.session.execute(
          text("DELETE FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND creation_complete = false"),
          {"id": credit_note_id, "c": str(ctx.company_id)},
        )
    except DBAPIError as cleanup_err:
      ctx.log.error("failed to clean up incomplete credit note", error=repr(cleanup_err), creditNoteId=credit_note_id)
    ctx.log.error("credit note items insert failed; rolled back", error=repr(e), creditNoteId=credit_note_id)
    return error_response_from_code(
      "INVOICE_CREATE_ITEMS_FAILED", ctx.log, request_id=ctx.request_id, details={"pgCode": pg_error_code(e), "pgMessage": get_error_message(e)}
    )

  try:
    async with ctx.session.begin_nested():
      await ctx.session.execute(
        text("""
          UPDATE invoices SET creation_complete = true, updated_at = :now
          WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND creation_complete = false
        """),
        {"now": _now(), "id": credit_note_id, "c": str(ctx.company_id)},
      )
  except DBAPIError as e:
    ctx.log.error("failed to mark credit note creation complete", error=repr(e), creditNoteId=credit_note_id)
    return error_response_from_code("INVOICE_CREATE_ITEMS_FAILED", ctx.log, request_id=ctx.request_id)

  try:
    async with ctx.session.begin_nested():
      complete = await _select_complete(ctx, credit_note_id, " AND i.creation_complete = true")
  except DBAPIError as e:
    ctx.log.error("failed to read completed credit note", error=repr(e))
    complete = None
  if complete is None:
    return error_response_from_code("INVOICE_CREATE_ITEMS_FAILED", ctx.log, request_id=ctx.request_id)

  # A credit note is only issued when the user sends it or marks it as sent: until then a non-editable draft with no
  # journal entry, and the original keeps its state.
  return _json({"data": mask_embedded_customer(complete)})
