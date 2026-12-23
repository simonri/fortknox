"""src/lib/invoices/invoice-payment-row.ts (ported early by invoicing.api.01): the single writer of invoice_payments
rows, the customer AR sub-ledger.

Every settlement path records its payment here. Without the row the payment has no DATE anywhere: the kontantmetod
bokslut cut-off, the Betalningar view and the voucher -> invoice reference map all read this table. `amount` is the
amount APPLIED to the invoice (new paid_amount minus the prior one), in INVOICE currency, never the cash received.

`source` is where the payment came from ('manual', 'bank', 'stripe', 'collections', 'link', 'import', 'setoff'): payments
on an invoice under collection are reported to the collections provider unless it collected them itself. `linkBasis` is why
the payment is linked to the invoice (api.bookkeeping.link_stamp); the TS requires it, and the banking doors still on the
old pin pass none, which leaves the columns null.

Params keep the TS's camelCase keys ({userId, companyId, invoice, paymentDate, newPaidAmount, journalEntryId,
transactionId?, exchangeRate?, notes?, source?, externalRef?, linkBasis?}), as the callers ported against the stub pass them; the result is
{ok: True, id} or {ok: False, error, code?} with `code` the SQLSTATE ('23505' = unique violation).
"""

import json
from collections.abc import Mapping
from typing import Any, Literal

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.link_stamp import LinkBasisInput, link_basis_columns_for
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.invoices.collection_forward_hook import schedule_collection_forward_drain
from api.money import from_double, round_ore, to_double

log = structlog.get_logger("invoice-payment-row")


def _applied_payment_amount(invoice: Mapping[str, Any], new_paid_amount: Any) -> Any:
  paid = invoice.get("paid_amount")
  return round_ore(to_double(new_paid_amount) - (to_double(paid) if paid is not None else 0.0))


async def record_invoice_payment_row(session: AsyncSession, params: Mapping[str, Any]) -> dict[str, Any]:
  invoice = params["invoice"]
  amount = _applied_payment_amount(invoice, params["newPaidAmount"])
  exchange_rate = params["exchangeRate"] if "exchangeRate" in params else invoice.get("exchange_rate")
  if isinstance(exchange_rate, float):
    # The JSON number PostgREST wrote (10.45), not the double's binary expansion.
    exchange_rate = from_double(exchange_rate)
  given: LinkBasisInput | None = params.get("linkBasis")
  link = link_basis_columns_for(given) if given else LinkBasisColumns(link_basis=None, link_evidence=None)
  try:
    async with session.begin_nested():
      row_id = (
        await session.execute(
          text("""
            INSERT INTO invoice_payments (
              user_id, company_id, invoice_id, payment_date, amount, currency, exchange_rate, journal_entry_id, transaction_id, notes,
              source, external_ref, link_basis, link_evidence
            )
            VALUES (
              CAST(:u AS uuid), CAST(:c AS uuid), CAST(:inv AS uuid), CAST(CAST(:d AS text) AS date), :amount, :cur, :rate,
              CAST(:je AS uuid), CAST(:tx AS uuid), :notes,
              :source, :external_ref, :link_basis, CAST(:link_evidence AS jsonb)
            )
            RETURNING id
          """),
          {
            "u": str(params["userId"]),
            "c": str(params["companyId"]),
            "inv": str(invoice["id"]),
            "d": str(params["paymentDate"]),
            "amount": amount,
            "cur": invoice.get("currency") or "SEK",
            "rate": exchange_rate,
            "je": str(params["journalEntryId"]) if params.get("journalEntryId") else None,
            "tx": str(params["transactionId"]) if params.get("transactionId") else None,
            "notes": params.get("notes"),
            "source": params.get("source"),
            "external_ref": params.get("externalRef"),
            "link_basis": link["link_basis"],
            "link_evidence": json.dumps(link["link_evidence"]) if link["link_evidence"] is not None else None,
          },
        )
      ).scalar_one_or_none()
  except DBAPIError as e:
    out: dict[str, Any] = {"ok": False, "error": pg_error_message(e)}
    code = pg_error_code(e)
    if code:
      out["code"] = code
    return out
  if row_id is None:
    return {"ok": False, "error": "no_row_returned"}
  # A payment on an invoice under collection waits in the forwarding outbox (a database trigger put it there).
  schedule_collection_forward_drain(params["companyId"])
  return {"ok": True, "id": str(row_id)}


async def remove_invoice_payment_row(
  session: AsyncSession,
  company_id: Any,
  payment_row_id: str | None,
  table: Literal["invoice_payments", "supplier_invoice_payments"] = "invoice_payments",
) -> bool:
  """Undo the row on a failed settlement. Best-effort: never raises, but a row that may be stranded is logged at
  error level. True when the row is gone."""
  if not payment_row_id:
    return True
  ctx = {"companyId": str(company_id), "invoicePaymentId": payment_row_id, **({} if table == "invoice_payments" else {"table": table})}
  try:
    async with session.begin_nested():
      await session.execute(
        text(f"DELETE FROM {table} WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"), {"id": payment_row_id, "c": str(company_id)}
      )
  except DBAPIError as e:
    log.error(f"{table} rollback failed (row may be stranded)", error=pg_error_message(e), **ctx)  # noqa: TRY400
    return False
  except Exception as e:
    log.error(f"{table} rollback threw (row may be stranded)", error=repr(e), **ctx)  # noqa: TRY400
    return False
  return True
