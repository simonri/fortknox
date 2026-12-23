"""The manual supplier payment: ports of src/app/api/supplier-invoices/[id]/mark-paid/route.ts and
mark-paid/preview/route.ts (purchasing.api.01).

  POST /supplier-invoices/{id}/mark-paid           book a payment ("Markera betald") and settle the invoice
  GET  /supplier-invoices/{id}/mark-paid/preview   the verifikat rows the POST would book, read-only

Both route on the invoice's booking state, not the current accounting_method: an invoice booked at receipt clears
2440, a never-booked kontantmetoden invoice books expense + input VAT at payment. The amount is in the invoice's
currency; every verifikat row is SEK, resolved from the ledger for a foreign invoice (#2955).

The seams are called as module attributes (entries.*, cancel_orphaned_entry.*, invoices.*) so the route tests replace
the same functions the TS tests mocked.
"""

import datetime as dt
from typing import Annotated, Any

from fastapi import Request
from starlette.responses import JSONResponse, Response

from api.accounts.ops import attempt
from api.bookkeeping import cancel_orphaned_entry, chart_vat_treatments, engine, supplier_invoice_underlag
from api.bookkeeping import supplier_invoice_entries as entries
from api.bookkeeping.booking_mode import cash_partial_block_reason
from api.bookkeeping.rows import pg_row, pg_value
from api.bookkeeping.service import is_bookkeeping_error
from api.bookkeeping.supplier_payment_amounts import resolve_supplier_payment_sek, supplier_payment_sek_input_issue
from api.common.api_schemas.purchasing import MarkSupplierInvoicePaidSchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext, with_route_context
from api.common.validate import ValidationFailed, validate_body
from api.common.zod import OMIT, ZCoerceNumber, ZodModel, ZString, gt, min_len, safe_parse, zod_output
from api.dimensions.resolver import coerce_dimensions_bag
from api.invoices import service as invoices
from api.money import js_math_round, js_round2, round_ore_double, to_double
from api.supplier_invoices.router import router
from api.supplier_invoices.rows import insert_rows, update_rows

_PAYABLE = ("registered", "approved", "partially_paid", "overdue")
_PAYABLE_SQL = "('registered', 'approved', 'partially_paid', 'overdue')"


_DEFAULT_PAYMENT_ACCOUNT = "1930"
"""1930 Företagskonto, credited when neither the request nor the settings name an account (#2550)."""


def _foreign_overpayment(invoice: dict[str, Any], amount: float) -> dict[str, Any] | None:
  """The refusal of a payment above what a foreign invoice still owes (no SEK on 244x stands behind the excess), kept here
  since resolveSupplierPaymentSek dropped it at f55bc8614, until this route asks plan_supplier_payment first
  (purchasing's delta of the mark-paid routes)."""
  remaining = to_double(invoice["remaining_amount"])
  if (invoice.get("currency") or "SEK") == "SEK" or amount <= remaining + 0.005:
    return None
  return {
    "field": "amount",
    "message": "amount exceeds remaining_amount: a foreign-currency invoice cannot be overpaid.",
    "attempted": amount,
    "remaining_amount": remaining,
  }


async def _fetch_invoice(ctx: RouteContext, invoice_id: str, supplier_columns: str) -> dict[str, Any] | None:
  """`.select('*, supplier:suppliers(...), items:supplier_invoice_items(*)').eq('id').eq('company_id').single()`: the
  embeds scoped to the invoice's company, the items in (sort_order, created_at, id) order. A non-uuid id is not
  found, as PostgREST's 22P02 took the same branch."""
  result = await attempt(
    ctx.session,
    f"""SELECT si.*,
              (SELECT {supplier_columns} FROM suppliers s WHERE s.id = si.supplier_id AND s.company_id = si.company_id) AS supplier,
              COALESCE((SELECT json_agg(i ORDER BY i.sort_order, i.created_at, i.id) FROM supplier_invoice_items i
                         WHERE i.supplier_invoice_id = si.id), '[]'::json) AS items
         FROM supplier_invoices si WHERE si.id = CAST(CAST(:id AS text) AS uuid) AND si.company_id = :c""",
    {"id": invoice_id, "c": ctx.company_id},
  )
  if result.error is not None or result.first is None:
    return None
  return pg_row(result.first)


async def _settings(ctx: RouteContext) -> dict[str, Any] | None:
  result = await attempt(
    ctx.session, "SELECT accounting_method, last_supplier_payment_account FROM company_settings WHERE company_id = :c", {"c": ctx.company_id}
  )
  return pg_row(result.first) if result.first is not None else None


def _guard_invoice(invoice: dict[str, Any]) -> dict[str, Any]:
  supplier = invoice.get("supplier") or {}
  return {
    "supplier_invoice_number": invoice.get("supplier_invoice_number"),
    "payment_reference": invoice.get("payment_reference"),
    "supplier_name": supplier.get("name"),
    "currency": invoice.get("currency"),
    "total": invoice.get("total"),
    "total_sek": invoice.get("total_sek"),
    "exchange_rate": invoice.get("exchange_rate"),
  }


def _utc_today() -> str:
  """`new Date().toISOString().split('T')[0]`: the UTC calendar date."""
  return dt.datetime.now(dt.UTC).date().isoformat()


@router.post("/supplier-invoices/{invoice_id}/mark-paid", summary="Mark a supplier invoice as paid", response_model=None)
@with_route_context("supplier_invoice.mark_paid", require_write=True)
async def mark_supplier_invoice_paid(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  session, company_id, user_id = ctx.session, ctx.company_id, ctx.user.id
  op_log = ctx.log.bind(supplierInvoiceId=invoice_id)
  try:
    body: dict[str, Any] = zod_output(await validate_body(request, MarkSupplierInvoicePaidSchema, log=op_log, operation="supplier_invoice.mark_paid"))
  except ValidationFailed as failed:
    return failed.response

  invoice = await _fetch_invoice(ctx, invoice_id, "row_to_json(s)")
  if invoice is None:
    return error_response_from_code("SI_NOT_FOUND", op_log, request_id=ctx.request_id)

  if invoice["status"] not in _PAYABLE:
    return error_response_from_code("SI_PAID_NOT_PAYABLE", op_log, request_id=ctx.request_id, details={"currentStatus": invoice["status"]})

  lines = body.get("lines")
  sek_input_issue = supplier_payment_sek_input_issue(
    currency=invoice.get("currency"),
    amount_sek=body.get("amount_sek"),
    exchange_rate_difference=body.get("exchange_rate_difference"),
    has_lines=bool(lines),
  )
  if sek_input_issue:
    return error_response_from_code("VALIDATION_ERROR", op_log, request_id=ctx.request_id, details=sek_input_issue)

  payment_date: str = body.get("payment_date") or _utc_today()
  # In the invoice's currency, like remaining_amount and the payment row.
  remaining = to_double(invoice["remaining_amount"])
  paid_before = to_double(invoice["paid_amount"])
  payment_amount = to_double(body.get("amount") or invoice["remaining_amount"])
  supplier: dict[str, Any] = invoice.get("supplier") or {}

  # Duplicate-payment guard: if a bank transaction already looks like this payment, surface it before booking a new
  # payment entry; `force` overrides. Skipped on partial payments, which are an explicit, deliberate action, and
  # then force overrides nothing, so it is not recorded as an override either.
  guard_applies = js_round2(payment_amount) >= js_round2(remaining)
  if body.get("force") and guard_applies:
    op_log.warning("duplicate-payment guard bypassed", reason="force=true", paymentAmount=payment_amount, paymentDate=payment_date)
  if not body.get("force") and guard_applies:
    candidates = await invoices.find_duplicate_payment_candidates_for_supplier_invoice(
      session,
      {"companyId": str(company_id), "invoice": _guard_invoice(invoice), "paymentAmount": payment_amount, "paymentDate": payment_date},
    )
    if len(candidates) > 0:
      return error_response_from_code("SI_PAID_LIKELY_DUPLICATE", op_log, request_id=ctx.request_id, details={"candidates": pg_value(candidates)})

  settings = await _settings(ctx)
  accounting_method = (settings or {}).get("accounting_method") or "accrual"
  payment_account: str | None = body.get("payment_account") or None

  # Route on the invoice's actual booking state: an invoice booked at receipt clears 2440 even after a switch to
  # kontantmetoden, or the supplier debt orphans on 2440 and expense + input VAT double-count.
  si_already_booked = bool(invoice.get("registration_journal_entry_id"))
  use_cash_entry = not si_already_booked and accounting_method == "cash"

  # The cash entry books the FULL invoice and takes no payment amount: refuse partials and part-paid completions of a
  # never-booked kontantmetoden invoice. Custom lines are not exempt (the dialog pre-fills the same full shape).
  cash_block = cash_partial_block_reason(
    invoice_already_booked=si_already_booked,
    accounting_method=accounting_method,
    prior_paid_amount=invoice.get("paid_amount"),
    pays_remaining_in_full=payment_amount >= remaining - 0.005,
  )
  if cash_block:
    return error_response_from_code(
      "SI_CASH_PARTIAL_UNSUPPORTED",
      op_log,
      request_id=ctx.request_id,
      details={"reason": cash_block, "payment_amount": payment_amount, "remaining_amount": remaining},
    )

  # The 2440 clearing books SEK resolved from the ledger, never the invoice-currency amount (#2955). Custom rows are
  # SEK already and the cash entry converts on its own.
  clearing_sek: Any = payment_amount
  exchange_rate_difference = body.get("exchange_rate_difference")
  if not lines and not use_cash_entry:
    overpaid = _foreign_overpayment(invoice, payment_amount)
    if overpaid:
      return error_response_from_code("VALIDATION_ERROR", op_log, request_id=ctx.request_id, details=overpaid)
    sek = await resolve_supplier_payment_sek(
      session, company_id, invoice, {"amount": payment_amount, "amountSek": body.get("amount_sek"), "exchangeRateDifference": exchange_rate_difference}
    )
    if not sek["ok"]:
      return error_response_from_code(sek["code"], op_log, request_id=ctx.request_id, details=sek["details"])
    clearing_sek = sek["clearingSek"]
    exchange_rate_difference = sek["exchangeRateDifference"]

  journal_entry_id: str | None = None
  try:
    if lines:
      total_debit = sum((to_double(line.get("debit_amount", 0)) for line in lines), 0.0)
      total_credit = sum((to_double(line.get("credit_amount", 0)) for line in lines), 0.0)
      if js_math_round((total_debit - total_credit) * 100) != 0 or total_debit <= 0:
        return error_response_from_code(
          "INVOICE_PAID_LINES_UNBALANCED", op_log, request_id=ctx.request_id, details={"totalDebit": total_debit, "totalCredit": total_credit}
        )
      fiscal_period_id = await engine.find_fiscal_period(session, company_id, payment_date)
      if not fiscal_period_id:
        return error_response_from_code("INVOICE_PAID_NO_FISCAL_PERIOD", op_log, request_id=ctx.request_id, details={"paymentDate": payment_date})
      source_type = "supplier_invoice_cash_payment" if use_cash_entry else "supplier_invoice_paid"
      desc = (
        f"Utbetalning leverantörsfaktura {invoice['supplier_invoice_number']}, {supplier['name']}"
        if supplier.get("name")
        else f"Utbetalning leverantörsfaktura {invoice['supplier_invoice_number']}"
      )
      je = await engine.create_journal_entry(
        session,
        company_id,
        user_id,
        {
          "fiscal_period_id": fiscal_period_id,
          "entry_date": payment_date,
          "description": desc,
          "source_type": source_type,
          "source_id": invoice["id"],
          "lines": lines,
        },
      )
      if je:
        journal_entry_id = str(je["id"])
    elif use_cash_entry:
      je = await entries.create_supplier_invoice_cash_entry(
        session,
        company_id,
        user_id,
        invoice,
        invoice.get("items") or [],
        payment_date,
        supplier.get("supplier_type") or "swedish_business",
        supplier.get("name"),
        payment_account or _DEFAULT_PAYMENT_ACCOUNT,
        # Foreign invoice: the SEK that left the account pins the entry to the payment-date rate, as a bank match does.
        body.get("amount_sek"),
      )
      if je:
        journal_entry_id = str(je["id"])
    else:
      je = await entries.create_supplier_invoice_payment_entry(
        session,
        company_id,
        user_id,
        invoice,
        clearing_sek,
        payment_date,
        exchange_rate_difference,
        supplier.get("name"),
        payment_account or _DEFAULT_PAYMENT_ACCOUNT,
      )
      if je:
        journal_entry_id = str(je["id"])
  except Exception as err:
    if is_bookkeeping_error(err):
      return error_response(err, op_log, request_id=ctx.request_id)
    op_log.error("failed to create payment journal entry", error=str(err))
    return error_response_from_code("SI_PAID_FAILED", op_log, request_id=ctx.request_id, details={"reason": get_error_message(err)})

  # Fail closed: every supplier payment posts a voucher. A helper that returned None (no open period) must not flip
  # the invoice, or the GL diverges from the AP sub-ledger.
  if not journal_entry_id:
    op_log.error("supplier mark-paid produced no journal entry; refusing to mark paid")
    return error_response_from_code("SI_PAID_FAILED", op_log, request_id=ctx.request_id, details={"reason": "no_journal_entry_created"})

  new_remaining = to_double(js_round2(remaining - payment_amount))
  new_paid_amount = to_double(js_round2(paid_before + payment_amount))
  is_fully_paid = new_remaining <= 0
  new_status = "paid" if is_fully_paid else "partially_paid"
  paid_at = invoices.paid_at_from_date(payment_date) if is_fully_paid else None

  updated = await update_rows(
    session,
    "supplier_invoices",
    {
      "status": new_status,
      "remaining_amount": max(0.0, new_remaining),
      "paid_amount": new_paid_amount,
      "paid_at": paid_at,
      "payment_journal_entry_id": journal_entry_id,
    },
    f"id = CAST(:id AS uuid) AND company_id = :c AND status IN {_PAYABLE_SQL}",
    {"id": invoice["id"], "c": company_id},
    returning="id",
  )
  if updated.error is not None:
    op_log.error("supplier invoice update failed", error=str(updated.error.orig))
    # The payment voucher posted but the invoice did not flip: cancel the orphan so the GL stays with the sub-ledger.
    await cancel_orphaned_entry.cancel_orphaned_payment_entry(
      session, company_id, user_id, journal_entry_id, "Automatiskt makulerad: fakturauppdatering misslyckades efter bokförd betalning"
    )
    return error_response(updated.error, op_log, request_id=ctx.request_id)
  if not updated.rows:
    # CAS guard: another request paid the invoice between our read and write.
    await cancel_orphaned_entry.cancel_orphaned_payment_entry(
      session, company_id, user_id, journal_entry_id, "Automatiskt makulerad: dubblettbokning förhindrad av samtidighetsskydd"
    )
    return error_response_from_code("SI_PAID_ALREADY", op_log, request_id=ctx.request_id, details={"reason": "race"})

  # The payment row: a later reversal derives its amount from it, so a missing row would desync a reversal of a
  # partial payment. On failure the invoice goes back to its pre-payment state and the voucher is cancelled.
  inserted = await insert_rows(
    session,
    "supplier_invoice_payments",
    {
      "user_id": user_id,
      "company_id": company_id,
      "supplier_invoice_id": invoice["id"],
      "payment_date": payment_date,
      "amount": payment_amount,
      "currency": invoice.get("currency"),
      "exchange_rate_difference": exchange_rate_difference or 0,
      "journal_entry_id": journal_entry_id,
      "notes": body.get("notes") or None,
    },
    returning="id",
  )
  if inserted.error is not None:
    op_log.error("failed to record supplier_invoice_payments row: rolling back", error=str(inserted.error.orig))
    # CAS: only undo OUR flip; a concurrent transition away from new_status is left alone.
    await update_rows(
      session,
      "supplier_invoices",
      {
        "status": invoice["status"],
        "remaining_amount": invoice["remaining_amount"],
        "paid_amount": invoice["paid_amount"],
        "paid_at": invoice.get("paid_at"),
        "payment_journal_entry_id": invoice.get("payment_journal_entry_id"),
      },
      "id = CAST(:id AS uuid) AND company_id = :c AND status = :s",
      {"id": invoice["id"], "c": company_id, "s": new_status},
      returning="id",
    )
    await cancel_orphaned_entry.cancel_orphaned_payment_entry(
      session, company_id, user_id, journal_entry_id, "Automatiskt makulerad: betalningspost kunde inte registreras"
    )
    return error_response_from_code("SI_PAID_FAILED", op_log, request_id=ctx.request_id, details={"reason": "payment_record_insert_failed"})

  # Warned about a possible double payment and booked anyway: one behandlingshistorik row naming the payment voucher
  # and what the guard would have flagged (BFNAR 2013:2 p. 9.16). After the payment, so the voucher exists; never
  # raises.
  if body.get("force") and guard_applies:
    await invoices.record_supplier_invoice_duplicate_guard_bypass(
      session,
      {
        "companyId": str(company_id),
        "invoice": {"id": invoice["id"], **_guard_invoice(invoice)},
        "paymentAmount": payment_amount,
        "paymentDate": payment_date,
        "paymentAccount": payment_account,
        "journalEntryId": journal_entry_id,
        "actor": {"user_id": str(user_id), "actor_type": "user"},
      },
    )

  # Fully settled: retire every transaction's suggestion pointer at this invoice (#1259). No exceptTransactionId: this
  # flow is not driven by a bank transaction.
  if is_fully_paid:
    await invoices.clear_settled_invoice_suggestions(session, company_id, "supplier_invoice", invoice["id"])

  # The underlag on a posted verifikat of the invoice (BFL 5 kap 6 §): a no-op when the document already sits on the
  # registration verifikat; non-fatal by construction.
  await supplier_invoice_underlag.anchor_supplier_invoice_document(session, company_id, invoice["id"])

  # supplier_invoice.paid once, when this payment settles the invoice in full. Best-effort.
  await invoices.emit_supplier_invoice_paid_if_settled(
    session,
    {
      "newStatus": new_status,
      "supplierInvoice": {**invoice, "paid_at": paid_at if paid_at is not None else invoice.get("paid_at")},
      "paymentAmount": payment_amount,
      "companyId": str(company_id),
      "userId": str(user_id),
    },
  )

  # Remember the chosen payment account for the next dialog, only when the caller picked one (the MCP / agent path
  # sends none and must not churn the setting).
  if payment_account and payment_account != (settings or {}).get("last_supplier_payment_account"):
    saved = await update_rows(
      session, "company_settings", {"last_supplier_payment_account": payment_account}, "company_id = :c", {"c": company_id}, returning="company_id"
    )
    if saved.error is not None:
      op_log.warning("failed to persist last_supplier_payment_account", error=str(saved.error.orig))

  return JSONResponse(
    {
      "success": True,
      "status": new_status,
      "paid_amount": new_paid_amount,
      "remaining_amount": max(0.0, new_remaining),
      "journal_entry_id": journal_entry_id,
    }
  )


class _PreviewQuery(ZodModel):
  amount: Annotated[ZCoerceNumber, gt(0)]
  payment_account: Annotated[ZString, min_len(1)] = OMIT
  # The SEK that left the payment account, as the POST body's amount_sek.
  amount_sek: Annotated[ZCoerceNumber, gt(0)] = OMIT


def _preview_line(line: dict[str, Any]) -> dict[str, Any]:
  """What the grid holds is what gets booked: a row keeps the bag it came with."""
  out = {
    "account_number": line["account_number"],
    "debit_amount": line["debit_amount"],
    "credit_amount": line["credit_amount"],
    "description": line.get("line_description") or "",
  }
  if line.get("dimensions"):
    out["dimensions"] = line["dimensions"]
  return out


@router.get("/supplier-invoices/{invoice_id}/mark-paid/preview", summary="Preview the supplier payment verifikat", response_model=None)
@with_route_context("supplier_invoice.mark_paid_preview")
async def preview_supplier_invoice_payment(request: Request, ctx: RouteContext, invoice_id: str) -> Response:
  params = request.query_params
  raw: dict[str, Any] = {"amount": params.get("amount")}
  if params.get("payment_account") is not None:
    raw["payment_account"] = params.get("payment_account")
  if params.get("amount_sek") is not None:
    raw["amount_sek"] = params.get("amount_sek")
  parsed = safe_parse(_PreviewQuery, raw)
  if not parsed.success:
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id)
  query: dict[str, Any] = zod_output(parsed.data)
  amount: float = query["amount"]
  amount_sek = query.get("amount_sek")

  # supplier_type drives the reverse-charge lines of the cash entry and the name goes into its line text.
  invoice = await _fetch_invoice(ctx, invoice_id, "json_build_object('supplier_type', s.supplier_type, 'name', s.name)")
  if invoice is None:
    return error_response_from_code("MATCH_INVOICE_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  sek_input_issue = supplier_payment_sek_input_issue(currency=invoice.get("currency"), amount_sek=amount_sek)
  if sek_input_issue:
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details=sek_input_issue)

  settings = await _settings(ctx)
  accounting_method = (settings or {}).get("accounting_method") or "accrual"
  credit_account = query.get("payment_account") or (settings or {}).get("last_supplier_payment_account") or _DEFAULT_PAYMENT_ACCOUNT

  si_already_booked = bool(invoice.get("registration_journal_entry_id"))
  use_cash_entry = not si_already_booked and accounting_method == "cash"

  # The POST refuses cash-method partials and part-paid completions of never-booked invoices: no preview of lines it
  # will never book.
  remaining_for_guard = invoice.get("remaining_amount")
  if remaining_for_guard is None:
    remaining_for_guard = invoice.get("total")
  cash_block = cash_partial_block_reason(
    invoice_already_booked=si_already_booked,
    accounting_method=accounting_method,
    prior_paid_amount=invoice.get("paid_amount"),
    pays_remaining_in_full=amount >= to_double(remaining_for_guard) - 0.005,
  )
  if cash_block:
    return error_response_from_code("SI_CASH_PARTIAL_UNSUPPORTED", ctx.log, request_id=ctx.request_id, details={"reason": cash_block})

  supplier: dict[str, Any] = invoice.get("supplier") or {}
  entry_type = "clearing"
  clearing_sek: Any = None
  if use_cash_entry:
    entry_type = "cash"
    # The same pure builder createSupplierInvoiceCashEntry books from, with the POST's inputs (no bank row is known
    # on this door, so no settledBankSek beyond amount_sek): a SEK invoice with display-only öresavrundning previews
    # the whole-krona payment and the 3740 residual the POST will book (#2852).
    try:
      built = entries.build_supplier_invoice_cash_lines(
        invoice,
        invoice.get("items") or [],
        supplier.get("supplier_type") or "swedish_business",
        {
          "supplierName": supplier.get("name"),
          "paymentAccount": credit_account,
          "settledBankSek": amount_sek,
          "chartVatTreatments": await chart_vat_treatments.fetch_chart_vat_treatments(ctx.session, ctx.company_id) if invoice.get("reverse_charge") else None,
        },
      )
    except Exception as err:
      # The POST's refusal of a foreign invoice with no usable rate, instead of previewing 1 EUR as 1 kr.
      if getattr(err, "code", None) == "SI_FX_RATE_MISSING":
        return error_response_from_code("SI_FX_RATE_MISSING", ctx.log, request_id=ctx.request_id, details={"invoice_currency": invoice.get("currency")})
      raise
    lines = [_preview_line(line) for line in built["lines"]]
    paid_sek: Any = built["bankSek"]
  else:
    # Clearing: Dr 2440 / Cr the payment account, the invoice's dimensions on both legs, in SEK resolved the way the
    # POST resolves it (the invoice-currency amount was once previewed and booked as kronor, #2955).
    overpaid = _foreign_overpayment(invoice, amount)
    if overpaid:
      return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id, details=overpaid)
    sek = await resolve_supplier_payment_sek(ctx.session, ctx.company_id, invoice, {"amount": amount, "amountSek": amount_sek})
    if not sek["ok"]:
      return error_response_from_code(sek["code"], ctx.log, request_id=ctx.request_id, details=sek["details"])
    built = entries.build_supplier_invoice_payment_lines(
      invoice,
      {
        "paymentAmount": sek["clearingSek"],
        "exchangeRateDifference": sek["exchangeRateDifference"],
        "supplierName": supplier.get("name"),
        "paymentAccount": credit_account,
      },
    )
    lines = [_preview_line(line) for line in built["lines"]]
    clearing_sek = sek["clearingSek"]
    paid_sek = round_ore_double(to_double(sek["clearingSek"]) - to_double(sek["exchangeRateDifference"] or 0))

  payload: dict[str, Any] = {
    "entry_type": entry_type,
    "lines": lines,
    "invoice_already_booked": si_already_booked,
    "accounting_method": accounting_method,
    # The amount is in the invoice's currency; every line is SEK.
    "currency": invoice.get("currency"),
    "clearing_sek": clearing_sek,
    "paid_sek": paid_sek,
  }
  # The settled invoice's bag, for a row the user adds while editing (absent when untagged).
  document_dimensions = coerce_dimensions_bag(invoice.get("default_dimensions"))
  if document_dimensions is not None:
    payload["document_dimensions"] = document_dimensions
  return JSONResponse(pg_value(payload))
