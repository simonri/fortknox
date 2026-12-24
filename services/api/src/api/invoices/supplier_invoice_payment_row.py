"""src/lib/invoices/supplier-invoice-payment-row.ts: the writer of supplier_invoice_payments rows, the twin of
invoice_payment_row. Behaving stub for purchasing.api.10 (recordSupplierInvoicePaymentRow, the TS body); invoicing.api.27
owns the file and ports removeSupplierInvoicePaymentRow.

`amount` is the debt this payment settled (new paid_amount minus the prior one), in INVOICE currency, never the cash that
left the bank. Params keep the TS's camelCase keys, as record_invoice_payment_row's do ({userId, companyId, invoice,
paymentDate, newPaidAmount, journalEntryId, transactionId?, exchangeRateDifference?, notes?, linkBasis}); the result is
{ok: True, id} or {ok: False, error, code?} with `code` the SQLSTATE.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.link_stamp import link_basis_columns_for
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.invoices.insert_row import insert_returning
from api.money import round_ore, to_double


async def record_supplier_invoice_payment_row(session: AsyncSession, params: Mapping[str, Any]) -> dict[str, Any]:
  invoice = params["invoice"]
  prior = invoice.get("paid_amount")
  currency = invoice.get("currency")
  difference = params.get("exchangeRateDifference")
  values = {
    "user_id": params["userId"],
    "company_id": params["companyId"],
    "supplier_invoice_id": invoice["id"],
    "payment_date": params["paymentDate"],
    "amount": round_ore(to_double(params["newPaidAmount"]) - (to_double(prior) if prior is not None else 0.0)),
    "currency": currency if currency is not None else "SEK",
    "exchange_rate_difference": difference if difference is not None else 0,
    # None only for a payment the old system booked (the reskontra import).
    "journal_entry_id": params["journalEntryId"],
    "transaction_id": params.get("transactionId"),
    "notes": params.get("notes"),
    **link_basis_columns_for(params["linkBasis"]),
  }
  try:
    async with session.begin_nested():
      row = await insert_returning(session, "supplier_invoice_payments", values)
  except DBAPIError as e:
    out: dict[str, Any] = {"ok": False, "error": pg_error_message(e)}
    if code := pg_error_code(e):
      out["code"] = code
    return out
  return {"ok": True, "id": row["id"]}
