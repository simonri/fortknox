"""src/lib/invoices/supplier-invoice-payment-row.ts: the single writer of supplier_invoice_payments rows, the AP
sub-ledger, the twin of record_invoice_payment_row.

`amount` is the debt this payment settled (new paid_amount minus the prior one), in INVOICE currency, never the cash that
left the bank: payment-sync reverses paid_amount by it, and an öre residual on 3740 is part of the debt while a bank fee on
6570 is not.

Params keep the TS's camelCase keys ({userId, companyId, invoice, paymentDate, newPaidAmount, journalEntryId, linkBasis,
transactionId?, exchangeRateDifference?, notes?}); the result is {ok: True, id} or {ok: False, error, code?} with `code` the
SQLSTATE ('23505' = unique violation).
"""

import json
from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.link_stamp import link_basis_columns_for
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.invoices.invoice_payment_row import remove_invoice_payment_row
from api.money import from_double, round_ore, to_double


async def record_supplier_invoice_payment_row(session: AsyncSession, params: Mapping[str, Any]) -> dict[str, Any]:
  invoice = params["invoice"]
  paid = invoice.get("paid_amount")
  difference = params.get("exchangeRateDifference")
  link = link_basis_columns_for(params["linkBasis"])
  try:
    async with session.begin_nested():
      row_id = (
        await session.execute(
          text("""
            INSERT INTO supplier_invoice_payments (
              user_id, company_id, supplier_invoice_id, payment_date, amount, currency, exchange_rate_difference, journal_entry_id,
              transaction_id, notes, link_basis, link_evidence
            )
            VALUES (
              CAST(:u AS uuid), CAST(:c AS uuid), CAST(:si AS uuid), CAST(CAST(:d AS text) AS date), :amount, :cur, :difference,
              CAST(:je AS uuid), CAST(:tx AS uuid), :notes, :link_basis, CAST(:link_evidence AS jsonb)
            )
            RETURNING id
          """),
          {
            "u": str(params["userId"]),
            "c": str(params["companyId"]),
            "si": str(invoice["id"]),
            "d": str(params["paymentDate"]),
            "amount": round_ore(to_double(params["newPaidAmount"]) - (to_double(paid) if paid is not None else 0.0)),
            "cur": invoice.get("currency") or "SEK",
            "difference": from_double(difference) if isinstance(difference, float) else (difference or 0),
            "je": str(params["journalEntryId"]) if params.get("journalEntryId") else None,
            "tx": str(params["transactionId"]) if params.get("transactionId") else None,
            "notes": params.get("notes"),
            "link_basis": link["link_basis"],
            "link_evidence": None if link["link_evidence"] is None else json.dumps(link["link_evidence"]),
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
  return {"ok": True, "id": str(row_id)}


async def remove_supplier_invoice_payment_row(session: AsyncSession, company_id: Any, payment_row_id: str | None) -> bool:
  """Undo the row on a failed settlement: see remove_invoice_payment_row. Never raises."""
  return await remove_invoice_payment_row(session, company_id, payment_row_id, "supplier_invoice_payments")
