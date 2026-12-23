"""The payment verifikat of a supplier-invoice bank match, from the plan planSupplierBankMatch returns (port of
lib/bookkeeping/supplier-bank-match-entry.ts).

Two thin dispatchers over the generators, side by side so the preview and the commit cannot pick different builders
or inputs: create_supplier_bank_match_entry books it (the dashboard POST and the v1 POST),
build_supplier_bank_match_lines returns the same lines, pure (the dashboard preview). Both hand every input the plan
carries (the 6570 bank fee and the 3740 SEK clearing debt included) to the builder.

The plan (SupplierBankMatchBooking of lib/invoices/apply-supplier-payment.ts) keeps the TS's camelCase keys:
  {kind: 'cash', settledBankSek, bankFeeSek?}
  {kind: 'clearing', paymentAmount, exchangeRateDifference?, bankFeeSek?, sekClearingDebt?,
   apInInvoiceCurrency?}
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import supplier_invoice_entries as entries


def _supplier_type(invoice: Mapping[str, Any]) -> str:
  return (invoice.get("supplier") or {}).get("supplier_type") or "swedish_business"


def _clearing_supplier_name(invoice: Mapping[str, Any], booking: Mapping[str, Any]) -> str | None:
  """The verifikat header names the supplier on a SEK clearing (#3231); the foreign leg's texts stay without it."""
  return (invoice.get("supplier") or {}).get("name") if booking.get("sekClearingDebt") is not None else None


async def create_supplier_bank_match_entry(session: AsyncSession, company_id: Any, user_id: Any, args: Mapping[str, Any]) -> dict[str, Any] | None:
  """Book the payment verifikat of a supplier bank match. None when no open period covers the transaction date.

  args: invoice, booking, paymentAccount, transaction ({id, cash_account_id, date, amount, currency}),
  posting? (the door's side of the purchase.paid event, read only while POSTING_EVENTS is on)."""
  invoice = args["invoice"]
  booking = args["booking"]
  payment_account = args["paymentAccount"]
  transaction = args["transaction"]
  posting = args.get("posting")
  if booking["kind"] == "cash":
    return await entries.create_supplier_invoice_cash_entry(
      session,
      company_id,
      user_id,
      invoice,
      invoice.get("items") or [],
      transaction["date"],
      _supplier_type(invoice),
      None,  # supplierName (unchanged default)
      payment_account,
      booking["settledBankSek"],
      transaction,
      booking.get("bankFeeSek"),
      posting,
    )
  return await entries.create_supplier_invoice_payment_entry(
    session,
    company_id,
    user_id,
    invoice,
    booking["paymentAmount"],
    transaction["date"],
    booking.get("exchangeRateDifference"),
    _clearing_supplier_name(invoice, booking),
    payment_account,
    transaction,
    booking.get("bankFeeSek"),
    booking.get("sekClearingDebt"),
    posting,
    booking.get("apInInvoiceCurrency"),
  )


def build_supplier_bank_match_lines(
  invoice: Mapping[str, Any],
  booking: Mapping[str, Any],
  payment_account: str,
  chart_vat_treatments: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
  """The lines create_supplier_bank_match_entry books for the same plan, without booking them, with the verifikat header
  text the booking writes ({description, lines, oreDiffSek}). `chart_vat_treatments` are the company's momskoder, which
  the booking reads for a reverse-charge invoice (fetch_chart_vat_treatments).
  Raises SupplierInvoiceFxRateMissingError (SI_FX_RATE_MISSING) for a kontantmetoden foreign invoice with no usable
  rate, as the booking does."""
  if booking["kind"] == "cash":
    built = entries.build_supplier_invoice_cash_lines(
      invoice,
      invoice.get("items") or [],
      _supplier_type(invoice),
      {
        "paymentAccount": payment_account,
        "settledBankSek": booking["settledBankSek"],
        "bankFeeSek": booking.get("bankFeeSek"),
        "chartVatTreatments": chart_vat_treatments,
      },
    )
    return {"description": built["description"], "lines": built["lines"], "oreDiffSek": built["oreDiffSek"]}
  built = entries.build_supplier_invoice_payment_lines(
    invoice,
    {
      "paymentAmount": booking["paymentAmount"],
      "exchangeRateDifference": booking.get("exchangeRateDifference"),
      "supplierName": _clearing_supplier_name(invoice, booking),
      "paymentAccount": payment_account,
      "bankFeeSek": booking.get("bankFeeSek"),
      "sekClearingDebt": booking.get("sekClearingDebt"),
      "apInInvoiceCurrency": booking.get("apInInvoiceCurrency"),
    },
  )
  return {"description": built["description"], "lines": built["lines"], "oreDiffSek": built["oreDiffSek"]}
