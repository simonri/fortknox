"""Supplier-invoice match routes (ports of src/app/api/transactions/[id]/match-supplier-invoice/route.ts and
match-supplier-invoice/preview/route.ts, banking.api.02):

  GET  /transactions/{id}/match-supplier-invoice/preview?supplier_invoice_id=   the verifikat rows the POST would book
  POST /transactions/{id}/match-supplier-invoice                               match an expense row to a supplier invoice

One payment plan for every door that matches a bank row to a supplier invoice (invoicing's planSupplierBankMatch):
the bank fee split (6570), the overshoot guard, öresavrundning (3740), the SEK and kursdifferens resolution and the
kontantmetoden refusals. The bank leg is the transaction's own cash account (resolve_settlement_account), never the
sticky last_supplier_payment_account of the manual mark-paid flow.
"""

from typing import Annotated, Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.accounts.ops import attempt
from api.agent.service import session_failure_response
from api.bookkeeping import chart_vat_treatments
from api.bookkeeping import supplier_bank_match_entry as bank_match
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.rows import pg_row
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.common import zod
from api.common.api_schemas.banking import MatchSupplierInvoiceSchema
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel, zod_output
from api.companies.accounting_method import SettingsRead, require_accounting_method
from api.dimensions.resolver import coerce_dimensions_bag
from api.invoices import service as invoices
from api.invoices.book_supplier_bank_match import supplier_bank_match_fx
from api.money import to_double
from api.supplier_invoices import registration_first
from api.transactions.endpoints import router as transactions_router

router = transactions_router  # the module's one router: its routes register on api.transactions.endpoints.router


class _PreviewQuery(ZodModel):
  """`z.object({ supplier_invoice_id: z.string().uuid() })`: Zod 4's RFC 9562 uuid format."""

  supplier_invoice_id: Annotated[str, zod.uuid()]


def _valid_uuid(value: str | None) -> bool:
  if value is None:
    return False
  try:
    _PreviewQuery.model_validate({"supplier_invoice_id": value})
  except ValidationError:
    return False
  return True


def _json(data: Any, status_code: int = 200) -> JSONResponse:
  return JSONResponse(jsonable_encoder(data), status_code=status_code)


async def _one(session: AsyncSession, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
  """`.single()`: the row as PostgREST's JSON, or None on no row or any error."""
  try:
    async with session.begin_nested():
      row = (await session.execute(text(sql), params)).mappings().one_or_none()
  except DBAPIError:
    return None
  return pg_row(row) if row else None


async def _supplier_invoice(session: AsyncSession, supplier_invoice_id: str, company_id: Any, *, supplier: str) -> dict[str, Any] | None:
  """`select('*, supplier:suppliers(<supplier>), items:supplier_invoice_items(*)')`."""
  return await _one(
    session,
    f"""
      SELECT si.*, (SELECT {supplier} FROM suppliers s WHERE s.id = si.supplier_id) AS supplier,
             COALESCE((SELECT json_agg(to_jsonb(it) ORDER BY it.sort_order, it.created_at, it.id)
                       FROM supplier_invoice_items it WHERE it.supplier_invoice_id = si.id), '[]'::json) AS items
      FROM supplier_invoices si WHERE si.id = CAST(:id AS uuid) AND si.company_id = :c
    """,
    {"id": supplier_invoice_id, "c": company_id},
  )


async def _settings_read(session: AsyncSession, company_id: Any) -> SettingsRead:
  read = await attempt(session, "SELECT accounting_method FROM company_settings WHERE company_id = :c", {"c": company_id})
  return SettingsRead(data=read.first, error=read.error)


# ── preview ────────────────────────────────────────────────────────────────────────────────────────────────────────


@router.get("/transactions/{transaction_id}/match-supplier-invoice/preview", summary="Preview a supplier-invoice match", response_model=None)
@with_route_context("transaction.match_supplier_invoice_preview")
async def match_supplier_invoice_preview(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """Read-only preview of the verifikat rows match-supplier-invoice would book: the POST's own plan and the same line
  builder with the same inputs (the 3740 öresavrundning, the 6570 bank fee, the kursdifferens and the invoice's
  dimensions on every leg), so it refuses exactly where the commit refuses. A deferring company's unbooked invoice
  (defer_invoice_booking) is booked first by the Bokför step: `registration_entry` is that verifikat as its dry run builds
  it, and `lines` the payment that clears it."""
  log = ctx.log
  supplier_invoice_id = request.query_params.get("supplier_invoice_id")
  if not _valid_uuid(supplier_invoice_id):
    return error_response_from_code(
      "VALIDATION_ERROR", log, request_id=ctx.request_id, details={"field": "supplier_invoice_id", "message": "supplier_invoice_id must be a UUID"}
    )
  assert supplier_invoice_id is not None

  transaction = await _one(
    ctx.session,
    "SELECT id, date, amount, currency, amount_sek, cash_account_id FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c",
    {"id": transaction_id, "c": ctx.company_id},
  )
  if transaction is None:
    return error_response_from_code("TX_CATEGORIZE_TX_NOT_FOUND", log, request_id=ctx.request_id)

  # supplier_type drives the reverse-charge lines of the cash entry, as in the POST.
  invoice = await _supplier_invoice(ctx.session, supplier_invoice_id, ctx.company_id, supplier="json_build_object('supplier_type', s.supplier_type)")
  if invoice is None:
    return error_response_from_code("MATCH_INVOICE_NOT_FOUND", log, request_id=ctx.request_id)

  # The preview shows the verifikat the match will post: an unreadable method refuses rather than show a shape it may not
  # book (accounted#58).
  accounting_method = require_accounting_method(await _settings_read(ctx.session, ctx.company_id))
  payment_account = await resolve_settlement_account(ctx.session, ctx.company_id, transaction["cash_account_id"], log)
  si_already_booked = bool(invoice.get("registration_journal_entry_id"))

  registration_plan = await registration_first.plan_registration_before_settlement(
    OperationContext(session=ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, log=log), invoice, {"settlementDate": transaction["date"]}
  )
  if not registration_plan["ok"]:
    return session_failure_response(registration_plan, log, ctx.request_id)
  books_registration_first = registration_plan["required"]

  fx = await supplier_bank_match_fx(
    ctx.session,
    ctx.company_id,
    invoice,
    transaction,
    pending_payable_sek=registration_plan["payableSek"] if books_registration_first else None,
    dry_run=True,
  )
  planned = invoices.plan_supplier_bank_match({"invoice": invoice, "transaction": transaction, "accountingMethod": accounting_method, **fx})
  if not planned["ok"]:
    return error_response_from_code(planned["code"], log, request_id=ctx.request_id, details=planned["details"])
  plan = planned["plan"]

  # The momskoder the cash booking reads for a reverse-charge invoice.
  treatments = (
    await chart_vat_treatments.fetch_chart_vat_treatments(ctx.session, ctx.company_id)
    if plan["booking"]["kind"] == "cash" and invoice.get("reverse_charge")
    else None
  )

  try:
    built = bank_match.build_supplier_bank_match_lines(invoice, plan["booking"], payment_account, treatments)
  except Exception as err:
    # The cash builder refuses a foreign invoice with no usable rate rather than posting it at 1 EUR = 1 SEK; the POST
    # answers the same code for the same row.
    if getattr(err, "code", None) == "SI_FX_RATE_MISSING":
      return error_response_from_code("SI_FX_RATE_MISSING", log, request_id=ctx.request_id, details={"invoice_currency": invoice["currency"]})
    raise

  lines = []
  for line in built["lines"]:
    out = {
      "account_number": line["account_number"],
      "debit_amount": line["debit_amount"],
      "credit_amount": line["credit_amount"],
      "description": line.get("line_description") if line.get("line_description") is not None else "",
    }
    # What the grid holds is what gets booked: a row the user edits keeps the bag it came with.
    if line.get("dimensions"):
      out["dimensions"] = line["dimensions"]
    lines.append(out)

  body: dict[str, Any] = {
    "entry_type": plan["booking"]["kind"],
    "lines": lines,
    "invoice_already_booked": si_already_booked,
    "accounting_method": accounting_method,
    # The registration verifikat the POST books before the payment, or null.
    "books_registration_first": books_registration_first,
    "registration_entry": registration_plan["entry"] if books_registration_first else None,
    # Drives the dialog's "markeras som betald" / öresavrundning copy.
    "is_fully_paid": plan["isFullyPaid"],
    "ore_rounding": built["oreDiffSek"] != 0,
    "bank_fee_sek": plan["bankFeeSek"],
  }
  # The settled invoice's bag, for a row the user adds while editing; left out (undefined) without one.
  document_dimensions = coerce_dimensions_bag(invoice.get("default_dimensions"))
  if document_dimensions is not None:
    body["document_dimensions"] = document_dimensions
  return _json(body)


# ── POST ───────────────────────────────────────────────────────────────────────────────────────────────────────────


@router.post("/transactions/{transaction_id}/match-supplier-invoice", summary="Match a transaction to a supplier invoice", response_model=None)
@with_route_context("transaction.match_supplier_invoice", require_write=True)
async def match_supplier_invoice(request: Request, ctx: RouteContext, transaction_id: str) -> Response:
  """Match a negative transaction (expense) to a supplier invoice: a person confirms a suggestion. The booking itself (the
  booked-row gate, plan, verifikat, ledger update, payment row, link, log, events) is book_supplier_bank_match, shared with the
  v1 door, the Inkorg and the debit of a bank payment order. A row that is already booked answers 409
  MATCH_SI_TX_ALREADY_BOOKED; the dialog then offers to reverse the row's own categorization and resends with
  storno_existing. A verifikat that already books the payment answers 409 MATCH_SI_POSSIBLE_DUPLICATE; "Skapa ny verifikation
  ändå" resends with force bound to it."""
  try:
    body = zod_output(await validate_body(request, MatchSupplierInvoiceSchema, log=ctx.log, operation="transaction.match_supplier_invoice"))
  except ValidationFailed as failed:
    return failed.response
  session, company_id, user_id, request_id = ctx.session, ctx.company_id, ctx.user.id, ctx.request_id
  supplier_invoice_id = str(body["supplier_invoice_id"])
  tx_log = ctx.log.bind(transactionId=transaction_id, supplierInvoiceId=supplier_invoice_id)

  transaction = await _one(session, "SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :c", {"id": transaction_id, "c": company_id})
  if transaction is None:
    return error_response_from_code("TX_CATEGORIZE_TX_NOT_FOUND", tx_log, request_id=request_id)
  if to_double(transaction["amount"]) >= 0:
    return error_response_from_code("MATCH_SI_NOT_EXPENSE", tx_log, request_id=request_id, details={"amount": transaction["amount"]})
  if transaction.get("supplier_invoice_id"):
    return error_response_from_code(
      "MATCH_SI_TX_ALREADY_LINKED", tx_log, request_id=request_id, details={"existingSupplierInvoiceId": transaction["supplier_invoice_id"]}
    )

  invoice = await _supplier_invoice(session, supplier_invoice_id, company_id, supplier="to_jsonb(s)")
  if invoice is None:
    return error_response_from_code("MATCH_SI_NOT_FOUND", tx_log, request_id=request_id)
  if invoice["status"] in ("paid", "credited"):
    return error_response_from_code("MATCH_SI_ALREADY_PAID", tx_log, request_id=request_id, details={"currentStatus": invoice["status"]})

  outcome = await invoices.book_supplier_bank_match(
    session,
    {
      "transaction": transaction,
      "invoice": invoice,
      "userId": user_id,
      "companyId": company_id,
      "log": tx_log,
      "customLines": body.get("lines"),
      "match": {"action": "matched", "method": "manual_confirm", "confidence": 1.0},
      "linkBasis": {"basis": "user_confirmed"},
      # Sent only by the dialog's "Återför och matcha", after a refusal named the verifikat.
      "stornoExisting": body.get("storno_existing"),
      # The dialog's "Skapa ny verifikation ändå", bound to the verifikat the guard named.
      "force": body.get("force"),
      "expectedJournalEntryId": str(body["expected_journal_entry_id"]) if body.get("expected_journal_entry_id") else None,
    },
  )
  if not outcome["ok"]:
    if outcome.get("error") is not None:
      return error_response(outcome["error"], tx_log, request_id=request_id)
    if outcome.get("details"):
      return error_response_from_code(outcome["code"], tx_log, request_id=request_id, details=outcome["details"])
    return error_response_from_code(outcome["code"], tx_log, request_id=request_id)

  plan = outcome["plan"]
  response = {
    "success": True,
    "invoice_status": plan["newStatus"],
    "paid_amount": plan["newPaidAmount"],
    "remaining_amount": plan["newRemaining"],
    "journal_entry_id": outcome["journalEntryId"],
  }
  # The registration verifikat this match booked first, when it did.
  if outcome["registrationJournalEntryId"]:
    response["registration_journal_entry_id"] = outcome["registrationJournalEntryId"]
  return _json(response)
