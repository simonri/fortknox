"""GET/POST /bookkeeping/fix-cash-mismatch (port of src/app/api/bookkeeping/fix-cash-mismatch/route.ts,
bookkeeping.api.01).

Remediates customer payments booked on the cash path (Dr 1930 / Cr 30xx / Cr 26xx, source_type
'invoice_cash_payment') for an invoice that also carries its own accrual verifikat: revenue and output VAT were
counted twice and 1510 Kundfordran never credited.

Detection: an invoice_payments row whose payment verifikat has source_type 'invoice_cash_payment' while the invoice
has its own journal_entry_id.

Remediation per affected payment:
  1. reverse_entry(payment verifikat): the storno cancels Dr 1930 / Cr 30xx / Cr 26xx;
  2. create_invoice_payment_journal_entry: posts the correct Dr 1930 / Cr 1510;
  3. re-link invoice_payments and the transaction to the new verifikat.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.bookkeeping import engine, invoice_entries
from api.bookkeeping.router import router
from api.bookkeeping.rows import pg_row, pg_value
from api.common.error_messages import get_error_message
from api.common.errors import error_response, error_response_from_code
from api.common.js_json import json_parse
from api.common.route_context import RouteContext, with_route_context
from api.common.zod import OMIT, ZodModel, ZString, safe_parse, uuid


@dataclass(frozen=True, slots=True)
class AffectedPayment:
  payment_id: str
  payment_journal_entry_id: str
  invoice_id: str
  invoice_number: str | None
  counterparty_name: str | None
  amount: Decimal
  payment_date: str
  transaction_id: str | None
  invoice_journal_entry_id: str

  def to_json(self) -> dict[str, Any]:
    return {
      "payment_id": self.payment_id,
      "payment_journal_entry_id": self.payment_journal_entry_id,
      "invoice_id": self.invoice_id,
      "invoice_number": self.invoice_number,
      "counterparty_name": self.counterparty_name,
      "amount": pg_value(self.amount),
      "payment_date": self.payment_date,
      "transaction_id": self.transaction_id,
      "invoice_journal_entry_id": self.invoice_journal_entry_id,
    }


async def find_affected(session: AsyncSession, company_id: Any) -> list[AffectedPayment]:
  # 1. Payment verifikat that took the (now-wrong) cash path.
  cash_entries = [
    pg_row(r)
    for r in (
      await session.execute(
        text("SELECT id, source_id, status FROM journal_entries WHERE company_id = :c AND source_type = 'invoice_cash_payment' AND status = 'posted'"),
        {"c": company_id},
      )
    )
    .mappings()
    .all()
  ]
  if not cash_entries:
    return []

  # 2. Affected iff the source invoice ALSO has its own journal_entry_id (1510 was booked on send).
  invoice_ids = list(dict.fromkeys(e["source_id"] for e in cash_entries if e["source_id"]))
  if not invoice_ids:
    return []
  invoices = (
    (
      await session.execute(
        text("""
          SELECT i.id, i.invoice_number, i.journal_entry_id, c.name AS customer_name
          FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id
          WHERE i.company_id = :c AND i.id = ANY(CAST(:ids AS uuid[])) AND i.journal_entry_id IS NOT NULL
        """),
        {"c": company_id, "ids": invoice_ids},
      )
    )
    .mappings()
    .all()
  )
  invoice_map = {
    str(i["id"]): {"invoice_number": i["invoice_number"], "invoice_journal_entry_id": str(i["journal_entry_id"]), "counterparty_name": i["customer_name"]}
    for i in invoices
  }

  # 3. The invoice_payments rows, to show and later re-link.
  affected_je_ids = [e["id"] for e in cash_entries if e["source_id"] in invoice_map]
  if not affected_je_ids:
    return []
  payments = (
    (
      await session.execute(
        text("""
          SELECT id, invoice_id, journal_entry_id, amount, payment_date, transaction_id FROM invoice_payments
          WHERE company_id = :c AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
        """),
        {"c": company_id, "ids": affected_je_ids},
      )
    )
    .mappings()
    .all()
  )

  out: list[AffectedPayment] = []
  for p in payments:
    inv = invoice_map[str(p["invoice_id"])]
    out.append(
      AffectedPayment(
        payment_id=str(p["id"]),
        payment_journal_entry_id=str(p["journal_entry_id"]),
        invoice_id=str(p["invoice_id"]),
        invoice_number=inv["invoice_number"],
        counterparty_name=inv["counterparty_name"],
        amount=p["amount"],
        payment_date=pg_value(p["payment_date"]),
        transaction_id=str(p["transaction_id"]) if p["transaction_id"] else None,
        invoice_journal_entry_id=inv["invoice_journal_entry_id"],
      )
    )
  return out


@router.get("/bookkeeping/fix-cash-mismatch", summary="Payments booked on the cash path for an accrued invoice", response_model=None)
@with_route_context("bookkeeping.fix_cash_mismatch.list")
async def list_cash_mismatch(ctx: RouteContext) -> Response:
  try:
    async with ctx.session.begin_nested():
      affected = await find_affected(ctx.session, ctx.company_id)
  except Exception as err:
    ctx.log.error("failed to detect cash-mismatch payments", error=repr(err))  # noqa: TRY400 - the TS log.error
    return error_response(err, ctx.log, request_id=ctx.request_id)
  return JSONResponse({"affected": [a.to_json() for a in affected]})


class PostSchema(ZodModel):
  # Either a single payment to fix, or omit to fix all currently detected.
  payment_id: Annotated[ZString, uuid()] = OMIT


@router.post("/bookkeeping/fix-cash-mismatch", summary="Re-book cash-path payments of accrued invoices", response_model=None)
@with_route_context("bookkeeping.fix_cash_mismatch.apply", require_write=True)
async def apply_cash_mismatch_fix(request: Request, ctx: RouteContext) -> Response:
  try:
    body: Any = json_parse(await request.body())
  except (ValueError, RecursionError):
    body = {}
  parsed = safe_parse(PostSchema, body)
  if not parsed.success or parsed.data is None:
    return error_response_from_code("VALIDATION_ERROR", ctx.log, request_id=ctx.request_id)
  payment_id = parsed.data.payment_id

  try:
    async with ctx.session.begin_nested():
      everything = await find_affected(ctx.session, ctx.company_id)
    targets = [p for p in everything if p.payment_id == payment_id] if payment_id else everything
  except Exception as err:
    ctx.log.error("failed to detect targets", error=repr(err))  # noqa: TRY400 - the TS log.error
    return error_response(err, ctx.log, request_id=ctx.request_id)

  if not targets:
    return JSONResponse({"fixed": 0, "results": []})

  results: list[dict[str, Any]] = []
  for t in targets:
    try:
      # Each step stands on its own, as each Supabase call did: a failure after the storno leaves the storno booked
      # (the TS's non-atomic remediation; the run reports the payment as failed).
      async with ctx.session.begin_nested():
        # Storno the wrong cash entry, restoring revenue + VAT to their single-counted state.
        storno = await engine.reverse_entry(ctx.session, ctx.company_id, ctx.user.id, t.payment_journal_entry_id)

      # Re-fetch the invoice for its currency / exchange-rate metadata; the customer name is best-effort.
      async with ctx.session.begin_nested():
        inv_row = (
          (
            await ctx.session.execute(
              text(
                "SELECT i.*, c.name AS customer_name FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id"
                + " WHERE i.id = CAST(:id AS uuid) AND i.company_id = :c"
              ),
              {"id": t.invoice_id, "c": ctx.company_id},
            )
          )
          .mappings()
          .one_or_none()
        )
      if inv_row is None:
        raise LookupError("invoice missing")
      invoice = pg_row(inv_row)
      customer_name = invoice.pop("customer_name")
      invoice["customer"] = {"name": customer_name} if invoice.get("customer_id") else None

      async with ctx.session.begin_nested():
        clearing = await invoice_entries.create_invoice_payment_journal_entry(
          ctx.session,
          ctx.company_id,
          ctx.user.id,
          invoice,
          t.payment_date,
          None,
          (customer_name if customer_name is not None else t.counterparty_name),
          t.amount,
        )
      if not clearing:
        raise LookupError("clearing entry creation returned null")

      # Re-link the invoice_payments row to the new (correct) verifikat.
      async with ctx.session.begin_nested():
        await ctx.session.execute(
          text("UPDATE invoice_payments SET journal_entry_id = CAST(:je AS uuid) WHERE id = CAST(:id AS uuid) AND company_id = :c"),
          {"je": clearing["id"], "id": t.payment_id, "c": ctx.company_id},
        )

      # Re-link the transaction too, restoring the full booked state reverse_entry reset (journal_entry_id,
      # is_business, category, reconciliation_method), as the match-invoice route's final update does.
      if t.transaction_id:
        try:
          async with ctx.session.begin_nested():
            await ctx.session.execute(
              text("""
                UPDATE transactions SET journal_entry_id = CAST(:je AS uuid), is_business = true, category = 'income_services',
                                        reconciliation_method = NULL
                WHERE id = CAST(:id AS uuid) AND company_id = :c
              """),
              {"je": clearing["id"], "id": t.transaction_id, "c": ctx.company_id},
            )
        except Exception as relink_err:
          ctx.log.warning("failed to relink transaction; voucher chain still correct via payment row", transactionId=t.transaction_id, error=str(relink_err))

      results.append(
        {
          "payment_id": t.payment_id,
          "ok": True,
          "old_journal_entry_id": t.payment_journal_entry_id,
          "storno_journal_entry_id": storno["id"],
          "new_journal_entry_id": clearing["id"],
        }
      )
    except Exception as err:
      ctx.log.error("remediation failed for payment", error=repr(err), paymentId=t.payment_id)  # noqa: TRY400 - the TS log.error
      results.append({"payment_id": t.payment_id, "ok": False, "old_journal_entry_id": t.payment_journal_entry_id, "error": get_error_message(err)})

  return JSONResponse({"fixed": sum(1 for r in results if r["ok"]), "failed": sum(1 for r in results if not r["ok"]), "results": results})
