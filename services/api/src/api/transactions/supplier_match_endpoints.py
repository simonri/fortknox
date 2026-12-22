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
from api.bookkeeping import engine
from api.bookkeeping import supplier_bank_match_entry as bank_match
from api.bookkeeping.cancel_orphaned_entry import cancel_orphaned_payment_entry
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.invoice_entries import bank_booking_context
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.bookkeeping.service import is_bookkeeping_error
from api.bookkeeping.settlement_account import resolve_settlement_account
from api.bookkeeping.supplier_invoice_underlag import anchor_supplier_invoice_document
from api.common import zod
from api.common.api_schemas.banking import MatchSupplierInvoiceSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import ZodModel, zod_output
from api.companies.accounting_method import SettingsRead, require_accounting_method
from api.dimensions.resolver import coerce_dimensions_bag
from api.events.bus import event_bus
from api.events.types import SupplierInvoiceMatchConfirmed, event
from api.invoices import service as invoices
from api.invoices.book_supplier_bank_match import supplier_bank_match_fx
from api.money import from_double, js_math_round, to_double
from api.supplier_invoices import registration_first
from api.transactions.endpoints import router as transactions_router

router = transactions_router  # the module's one router: its routes register on api.transactions.endpoints.router

_OPEN = ("registered", "approved", "partially_paid", "overdue")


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


def _db_number(value: Any) -> Any:
  """A plan amount as the numeric PostgREST wrote: a JS number's own digits (a double's shortest round-trip form), not
  its binary expansion."""
  return from_double(value) if isinstance(value, float) else value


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


async def _accounting_method(session: AsyncSession, company_id: Any) -> str:
  settings = await _one(session, "SELECT accounting_method FROM company_settings WHERE company_id = :c", {"c": company_id})
  return (settings or {}).get("accounting_method") or "accrual"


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

  try:
    built = bank_match.build_supplier_bank_match_lines(invoice, plan["booking"], payment_account)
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
  """Match a negative transaction (expense) to a supplier invoice: book the payment verifikat from the plan, settle the
  invoice under an optimistic lock, record the supplier_invoice_payments row and link the transaction."""
  try:
    body = zod_output(await validate_body(request, MatchSupplierInvoiceSchema, log=ctx.log, operation="transaction.match_supplier_invoice"))
  except ValidationFailed as failed:
    return failed.response
  session, company_id, user_id, request_id = ctx.session, ctx.company_id, ctx.user.id, ctx.request_id
  supplier_invoice_id = str(body["supplier_invoice_id"])
  custom_lines = body.get("lines")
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

  accounting_method = await _accounting_method(session, company_id)

  # Credit the cash account THIS transaction belongs to, never the sticky last_supplier_payment_account.
  payment_account = await resolve_settlement_account(session, company_id, transaction["cash_account_id"], tx_log)

  # The one payment plan, refused here BEFORE any verifikat so a doomed match never burns a voucher number.
  fx = await supplier_bank_match_fx(session, company_id, invoice, transaction)
  planned = invoices.plan_supplier_bank_match({"invoice": invoice, "transaction": transaction, "accountingMethod": accounting_method, **fx})
  if not planned["ok"]:
    return error_response_from_code(planned["code"], tx_log, request_id=request_id, details=planned["details"])
  plan = planned["plan"]

  supplier = invoice.get("supplier") or {}
  desc = (
    f"Utbetalning leverantörsfaktura {invoice['supplier_invoice_number']}, {supplier['name']}"
    if supplier.get("name")
    else f"Utbetalning leverantörsfaktura {invoice['supplier_invoice_number']}"
  )

  # One open-period gate for every booking shape below.
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, transaction["date"])
  if not fiscal_period_id:
    return error_response_from_code("INVOICE_PAID_NO_FISCAL_PERIOD", tx_log, request_id=request_id, details={"paymentDate": transaction["date"]})

  journal_entry_id: str | None = None
  try:
    if custom_lines:
      total_debit = 0.0
      total_credit = 0.0
      for line in custom_lines:
        total_debit += to_double(line["debit_amount"])
        total_credit += to_double(line["credit_amount"])
      if js_math_round((total_debit - total_credit) * 100) != 0 or total_debit <= 0:
        return error_response_from_code(
          "INVOICE_PAID_LINES_UNBALANCED", tx_log, request_id=request_id, details={"totalDebit": total_debit, "totalCredit": total_credit}
        )
      source_type = "supplier_invoice_cash_payment" if plan["booking"]["kind"] == "cash" else "supplier_invoice_paid"
      journal_entry = await engine.create_journal_entry(
        session,
        company_id,
        user_id,
        {
          "fiscal_period_id": fiscal_period_id,
          "entry_date": transaction["date"],
          "description": desc,
          "source_type": source_type,
          "source_id": invoice["id"],
          "bank_booking_context": [bank_booking_context(transaction, payment_account)],
          "lines": custom_lines,
        },
      )
    else:
      # The generator the plan names, with every input it carries: the same call the v1 door books with, and the lines
      # the preview shows.
      journal_entry = await bank_match.create_supplier_bank_match_entry(
        session, company_id, user_id, {"invoice": invoice, "booking": plan["booking"], "paymentAccount": payment_account, "transaction": transaction}
      )
    if journal_entry:
      journal_entry_id = str(journal_entry["id"])
  except Exception as err:
    tx_log.error("failed to create supplier invoice payment journal entry", error=str(err))
    # A failed payment voucher fails the whole match. A foreign invoice with no usable rate maps to the registered 400
    # (dispatch on its code), a bookkeeping error to its own structured answer.
    if getattr(err, "code", None) == "SI_FX_RATE_MISSING":
      return error_response(err, tx_log, request_id=request_id)
    if is_bookkeeping_error(err):
      return error_response(err, tx_log, request_id=request_id)
    return error_response_from_code("MATCH_SI_JE_FAILED", tx_log, request_id=request_id, details={"reason": get_error_message(err)})

  if not journal_entry_id:
    return error_response_from_code("MATCH_SI_JE_FAILED", tx_log, request_id=request_id)

  # Ledger update from the plan computed up front. An öre-absorbed settlement reports remaining 0 / status paid: the
  # residual lives on 3740, not the supplier ledger.
  new_remaining, new_paid_amount = plan["newRemaining"], plan["newPaidAmount"]
  is_fully_paid, new_status, settled_amount = plan["isFullyPaid"], plan["newStatus"], plan["settledAmount"]
  paid_at = invoices.paid_at_from_date(transaction["date"]) if is_fully_paid else None

  try:
    async with session.begin_nested():
      updated_rows = (
        await session.execute(
          text("""
            UPDATE supplier_invoices
               SET status = :status, remaining_amount = :remaining, paid_amount = :paid, paid_at = CAST(CAST(:paid_at AS text) AS timestamptz),
                   payment_journal_entry_id = CAST(:je AS uuid), transaction_id = CAST(:tx AS uuid)
             WHERE id = CAST(:id AS uuid) AND company_id = :c AND status IN ('registered', 'approved', 'partially_paid', 'overdue')
            RETURNING id
          """),
          {
            "status": new_status,
            "remaining": _db_number(new_remaining),
            "paid": _db_number(new_paid_amount),
            "paid_at": paid_at,
            "je": journal_entry_id,
            "tx": transaction_id,
            "id": supplier_invoice_id,
            "c": company_id,
          },
        )
      ).all()
  except DBAPIError as e:
    tx_log.error("failed to update supplier invoice", error=pg_error_message(e))
    return error_response(e, tx_log, request_id=request_id)

  if not updated_rows:
    # CAS guard: settled by a concurrent request between our read and write. The payment voucher just posted belongs
    # to no payment: cancel it and document the gap (mirrors mark-paid).
    await cancel_orphaned_payment_entry(
      session, company_id, user_id, journal_entry_id, "Automatiskt makulerad: dubblettbokning förhindrad av samtidighetsskydd"
    )
    return error_response_from_code("MATCH_SI_NOT_OPEN", tx_log, request_id=request_id)

  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id, transaction_id)
          VALUES (:u, :c, CAST(:si AS uuid), CAST(CAST(:d AS text) AS date), :amount, :currency, CAST(:je AS uuid), CAST(:tx AS uuid))
        """),
        {
          "u": user_id,
          "c": company_id,
          "si": supplier_invoice_id,
          "d": transaction["date"],
          # The debt settled, including any 3740 adjustment; the cash stays on the bank row and the payment account's line.
          "amount": _db_number(settled_amount),
          "currency": invoice["currency"],
          "je": journal_entry_id,
          "tx": transaction_id,
        },
      )
  except DBAPIError as e:
    if pg_error_code(e) == "23505":
      return error_response_from_code("MATCH_SI_DUPLICATE_PAYMENT", tx_log, request_id=request_id)
    tx_log.error("failed to record supplier invoice payment", error=pg_error_message(e))
    return error_response_from_code("MATCH_SI_RECORD_PAYMENT_FAILED", tx_log, request_id=request_id)

  # The invoice is settled: every OTHER transaction still suggesting it is dead (issue #1259).
  if is_fully_paid:
    await invoices.clear_settled_invoice_suggestions(session, str(company_id), "supplier_invoice", supplier_invoice_id, {"exceptTransactionId": transaction_id})

  try:
    async with session.begin_nested():
      await session.execute(
        text("""
          UPDATE transactions SET supplier_invoice_id = CAST(:si AS uuid), potential_supplier_invoice_id = NULL, journal_entry_id = CAST(:je AS uuid),
                 is_business = true
           WHERE id = CAST(:id AS uuid) AND company_id = :c
        """),
        {"si": supplier_invoice_id, "je": journal_entry_id, "id": transaction_id, "c": company_id},
      )
  except DBAPIError as e:
    tx_log.error("failed to link transaction to supplier invoice", error=pg_error_message(e))
    return error_response_from_code("MATCH_SI_LINK_TX_FAILED", tx_log, request_id=request_id)

  # A document pinned to the transaction goes onto the payment verifikat (BFL 5 kap 6 §), only while it serves no
  # other verifikat. Non-fatal: the match is already committed.
  if transaction.get("document_id"):
    try:
      async with session.begin_nested():
        await session.execute(
          text("""
            UPDATE document_attachments SET journal_entry_id = CAST(:je AS uuid)
             WHERE id = CAST(:doc AS uuid) AND company_id = :c AND journal_entry_id IS NULL AND is_current_version = true
          """),
          {"je": journal_entry_id, "doc": transaction["document_id"], "c": company_id},
        )
    except DBAPIError as e:
      tx_log.warning(
        "failed to link transaction document to payment JE (non-critical)",
        error=pg_error_message(e),
        documentId=transaction["document_id"],
        journalEntryId=journal_entry_id,
      )

  # The supplier invoice's own retained document must sit on a posted verifikat too (no-op when already anchored).
  await anchor_supplier_invoice_document(session, company_id, supplier_invoice_id)

  await invoices.log_match_event(
    session,
    user_id,
    transaction_id,
    "matched",
    {
      "supplierInvoiceId": supplier_invoice_id,
      "matchConfidence": 1.0,
      "matchMethod": "manual_confirm",
      "newState": {"status": new_status, "paid_amount": new_paid_amount, "remaining_amount": new_remaining},
    },
  )

  settled_invoice = {
    **invoice,
    "status": new_status,
    "remaining_amount": new_remaining,
    "paid_amount": new_paid_amount,
    "paid_at": paid_at,
    "payment_journal_entry_id": journal_entry_id,
    "transaction_id": transaction_id,
  }
  try:
    await event_bus.emit(
      event(
        SupplierInvoiceMatchConfirmed(
          supplier_invoice=settled_invoice,
          transaction={
            **transaction,
            "supplier_invoice_id": supplier_invoice_id,
            "potential_supplier_invoice_id": None,
            "journal_entry_id": journal_entry_id,
            "is_business": True,
          },
          user_id=str(user_id),
          company_id=str(company_id),
        )
      ),
      session=session,
    )
  except Exception as err:
    tx_log.warning("supplier_invoice.match_confirmed event emission failed", error=str(err))
  # A match that settles the invoice in full is its supplier_invoice.paid transition; the CAS admits one winner.
  await invoices.emit_supplier_invoice_paid_if_settled(
    session,
    {"newStatus": new_status, "supplierInvoice": settled_invoice, "paymentAmount": settled_amount, "userId": str(user_id), "companyId": str(company_id)},
  )

  return _json(
    {"success": True, "invoice_status": new_status, "paid_amount": new_paid_amount, "remaining_amount": new_remaining, "journal_entry_id": journal_entry_id}
  )
