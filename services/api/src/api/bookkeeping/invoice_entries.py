"""Customer-invoice verifikat (lib/bookkeeping/invoice-entries.ts).

Ported early by bookkeeping.api.01: createInvoicePaymentJournalEntry, with what it needs of invoice-lines.ts
(buildInvoiceDescription, headerToSekOrThrow), invoice-accounts.ts (InvoiceFxRateMissingError) and
bank-booking-context.ts (bankBookingContext). createInvoiceJournalEntry, buildInvoiceJournalEntryInput,
createCreditNoteJournalEntry and createInvoiceCashEntry stay with bookkeeping.api.06.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import service as currency
from api.bookkeeping import engine
from api.dimensions import service as dimensions
from api.money import Number, js_round2, round_ore, to_double

log = structlog.get_logger("invoice-entries")

INVOICE_FX_RATE_MISSING = "INVOICE_FX_RATE_MISSING"


class InvoiceFxRateMissingError(Exception):
  """A foreign-currency invoice with no rate and no stored SEK amount: refuse rather than post 1 unit = 1 SEK
  (invoice-accounts.ts)."""

  code = INVOICE_FX_RATE_MISSING

  def __init__(self, currency_: str) -> None:
    super().__init__(f"Invoice is in {currency_} but has no exchange rate on file; refusing to post it as if 1 {currency_} = 1 SEK.")
    self.currency = currency_
    self.code = INVOICE_FX_RATE_MISSING  # type: ignore[misc]
    self.name = "InvoiceFxRateMissingError"


def header_to_sek_or_throw(amount: Any, amount_sek: Any, currency_: str | None, exchange_rate: Any) -> Any:
  """invoice-lines.ts headerToSekOrThrow: the header amount in SEK, or InvoiceFxRateMissingError."""
  sek = currency.resolve_sek_amount_or_null(amount, amount_sek, currency_, exchange_rate)
  if sek is None:
    raise InvoiceFxRateMissingError(currency_ or "okänd valuta")
  return sek


def build_invoice_description(prefix: str, invoice_number: str | None, counterparty_name: str | None = None, invoice_id: str | None = None) -> str:
  """invoice-lines.ts buildInvoiceDescription: the event, the invoice number (or a draft tag) and the counterparty."""
  tag = invoice_number if invoice_number is not None else (f"utkast {invoice_id[:8]}" if invoice_id else None)
  tag_part = f" {tag}" if tag else ""
  return f"{prefix}{tag_part}, {counterparty_name}" if counterparty_name else f"{prefix}{tag_part}"


def bank_booking_context(transaction: dict[str, Any], settlement_account: str, target_cash_account_id: str | None = None) -> dict[str, Any]:
  """bank-booking-context.ts bankBookingContext: the bank line a verifikat books, as journal_entries stores it."""
  context = {
    "transaction_id": transaction["id"],
    "cash_account_id": transaction.get("cash_account_id"),
    "settlement_account": settlement_account,
    "date": transaction["date"],
    "amount": transaction["amount"],
    "currency": transaction.get("currency") or "SEK",
  }
  if target_cash_account_id:
    context["target_cash_account_id"] = target_cash_account_id
  return context


def books_bank_line_in_bank_direction(lines: Sequence[Mapping[str, Any]], settlement_account: str, amount: Any) -> bool:
  """bank-booking-context.ts booksBankLineInBankDirection (bookkeeping.api.02): whether the lines book the transaction
  on its bank ledger in the bank's direction (a withdrawal credits the ledger, a deposit debits it), as the
  guard_bank_booking_context trigger requires. A zero amount has no direction and is left to the database."""
  if amount == 0:
    return True
  return any(
    line["account_number"] == settlement_account and ((line["credit_amount"] or 0) > 0 if amount < 0 else (line["debit_amount"] or 0) > 0) for line in lines
  )


def _number(value: Any) -> bool:
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def _invoice_outstanding_amount(invoice: dict[str, Any]) -> Decimal:
  """What the payment settles: remaining_amount when it is maintained (> 0), else total less prior payments less the
  ROT/RUT share that was never the customer's (a reclaimed deduction is theirs again)."""
  remaining = invoice.get("remaining_amount")
  if _number(remaining) and to_double(remaining) > 0:
    return round_ore(remaining)
  paid = invoice.get("paid_amount") if _number(invoice.get("paid_amount")) else 0
  deduction = invoice.get("deduction_total") if _number(invoice.get("deduction_total")) else 0
  reclaimed = invoice.get("deduction_reclaimed_total") if _number(invoice.get("deduction_reclaimed_total")) else 0
  return round_ore(to_double(invoice["total"]) - to_double(paid) - to_double(deduction) + to_double(reclaimed))


async def create_invoice_payment_journal_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: dict[str, Any],
  payment_date: str,
  exchange_rate_difference: Number | None = None,
  customer_name: str | None = None,
  payment_amount: Number | None = None,
  settlement_account_number: str = "1930",
  bank_transaction: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
  """createInvoicePaymentJournalEntry: Dr settlement account (1930) / Cr 1510 for the payment, with a 3960/7960 line for
  a full foreign-currency payment's rate difference. None when no open fiscal period covers the payment date."""
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, payment_date)
  if not fiscal_period_id:
    log.warning("No open fiscal period found for payment date:", paymentDate=payment_date)
    return None

  is_partial = payment_amount is not None
  desc = build_invoice_description(
    "Delbetalning kundfaktura" if is_partial else "Inbetalning kundfaktura", invoice.get("invoice_number"), customer_name, str(invoice["id"])
  )
  # The invoice's default dimensions bag on every leg, the FX result lines included.
  default_dimensions = dimensions.coerce_dimensions_bag(invoice.get("default_dimensions"))

  outstanding = _invoice_outstanding_amount(invoice)
  settles_full_total = abs(to_double(outstanding) - to_double(invoice["total"])) < 0.005
  currency_, rate = invoice.get("currency"), invoice.get("exchange_rate")
  if is_partial:
    booked = header_to_sek_or_throw(payment_amount, None, currency_, rate)
  elif settles_full_total:
    booked = header_to_sek_or_throw(invoice["total"], invoice.get("total_sek"), currency_, rate)
  else:
    booked = header_to_sek_or_throw(outstanding, None, currency_, rate)

  lines: list[dict[str, Any]] = []
  if not is_partial and exchange_rate_difference and to_double(exchange_rate_difference) != 0:
    # Receivables: a positive difference is a gain (received more), a negative one a loss.
    difference = to_double(exchange_rate_difference)
    actual_sek_received = to_double(booked) + difference
    lines.append({"account_number": settlement_account_number, "debit_amount": js_round2(actual_sek_received), "credit_amount": 0, "line_description": desc})
    lines.append({"account_number": "1510", "debit_amount": 0, "credit_amount": js_round2(booked), "line_description": desc})
    if difference > 0:
      lines.append({"account_number": "3960", "debit_amount": 0, "credit_amount": js_round2(difference), "line_description": "Valutakursvinst"})
    else:
      lines.append({"account_number": "7960", "debit_amount": js_round2(abs(difference)), "credit_amount": 0, "line_description": "Valutakursförlust"})
  else:
    lines.append({"account_number": settlement_account_number, "debit_amount": js_round2(booked), "credit_amount": 0, "line_description": desc})
    lines.append({"account_number": "1510", "debit_amount": 0, "credit_amount": js_round2(booked), "line_description": desc})

  if default_dimensions:
    for line in lines:
      line["dimensions"] = dict(default_dimensions)

  input_: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": payment_date,
    "description": desc,
    "source_type": "invoice_paid",
    "source_id": str(invoice["id"]),
    "lines": lines,
  }
  if bank_transaction:
    input_["bank_booking_context"] = [bank_booking_context(bank_transaction, settlement_account_number)]
  return await engine.create_journal_entry(session, company_id, user_id, input_)
