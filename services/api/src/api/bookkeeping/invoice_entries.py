"""Customer-invoice verifikat (port of lib/bookkeeping/invoice-entries.ts): the engine wrappers that book the pure
lines of api.bookkeeping.invoice_lines.

createInvoicePaymentJournalEntry was ported early by bookkeeping.api.01 (with bank-booking-context.ts's
bankBookingContext; its booksForeignAmountAsKronor and withBankLegCurrency by bookkeeping.delta.18); bookkeeping.api.06
adds createInvoiceJournalEntry, buildInvoiceJournalEntryInput, createCreditNoteJournalEntry and createInvoiceCashEntry.
The TS re-exports of invoice-accounts.ts and invoice-lines.ts are kept as re-exports here.
"""

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.bookkeeping.invoice_lines import INVOICE_FX_RATE_MISSING as INVOICE_FX_RATE_MISSING
from api.bookkeeping.invoice_lines import InvoiceFxRateMissingError as InvoiceFxRateMissingError
from api.bookkeeping.invoice_lines import build_credit_note_lines, build_invoice_registration_lines, invoice_cash_bank_sek
from api.bookkeeping.invoice_lines import build_invoice_cash_lines as build_invoice_cash_lines
from api.bookkeeping.invoice_lines import build_invoice_description as build_invoice_description
from api.bookkeeping.invoice_lines import header_to_sek_or_throw as header_to_sek_or_throw
from api.bookkeeping.service import get_output_vat_account as get_output_vat_account
from api.bookkeeping.service import get_revenue_account as get_revenue_account
from api.currency.currency_utils import is_kronor_currency, resolve_sek_amount_or_null
from api.dimensions import service as dimensions
from api.money import Number, equal_ore, js_round2, round_ore, to_double

log = structlog.get_logger("invoice-entries")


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


def books_foreign_amount_as_kronor(lines: Sequence[Mapping[str, Any]], settlement_account: str, transaction: Mapping[str, Any]) -> bool:
  """bank-booking-context.ts booksForeignAmountAsKronor: whether the lines book a foreign-currency row that has no SEK
  value (neither amount_sek nor exchange_rate: the rate lookup failed at ingest) with its foreign amount on the bank
  ledger as if it were kronor. The booking dialog prefills that figure when the row has no rate (accounted#58), and
  journal lines are always SEK. Kronor typed from the bank statement are a real booking, so only that signature is
  refused: a bank-ledger line equal to the foreign amount. A row with a SEK value, or in SEK, never matches."""
  currency = transaction.get("currency")
  if is_kronor_currency(currency):
    return False
  if resolve_sek_amount_or_null(transaction["amount"], transaction.get("amount_sek"), currency, transaction.get("exchange_rate")) is not None:
    return False
  foreign = abs(transaction["amount"])
  if foreign == 0:
    return False
  return any(
    line["account_number"] == settlement_account and (equal_ore(line["debit_amount"], foreign) or equal_ore(line["credit_amount"], foreign)) for line in lines
  )


def with_bank_leg_currency(lines: list[dict[str, Any]], contexts: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
  """bank-booking-context.ts withBankLegCurrency: the lines with each foreign bank row's own figure on the line that
  books it, `currency` + `amount_in_currency` (the magnitude; readers take the direction from the debit or credit
  side, see ledger_line_amount_in).

  Journal lines are kronor. On a cash account kept in another currency the only figure reconciliation can read in that
  currency is amount_in_currency on the bank line; without it the line is unconvertible and the account answers
  gl_lines_missing_currency_amount (crm#1590). Every door that books a bank row declares the row and its ledger account
  in bank_booking_context, so the engine stamps the figure once, instead of each line builder remembering to.

  The figure is the bank's, whatever kronor the line carries. Stamped only where the line is unambiguous: one foreign
  row on the account and side, exactly one line there, and that line not already carrying a foreign label or figure.
  SEK rows are untouched. A posted line is never stamped afterwards (BFL 5 kap 5 §)."""
  if not contexts:
    return lines

  def side_of(amount: Any) -> str:
    return "credit_amount" if amount < 0 else "debit_amount"

  def slot(context: Mapping[str, Any]) -> tuple[str, str]:
    return context["settlement_account"], side_of(context["amount"])

  rows_per_slot = Counter(slot(c) for c in contexts)
  out = lines
  for c in contexts:
    if is_kronor_currency(c["currency"]) or not math.isfinite(c["amount"]) or c["amount"] == 0 or rows_per_slot[slot(c)] != 1:
      continue
    account, side = slot(c)
    on_slot = [i for i, line in enumerate(lines) if line["account_number"] == account and (line.get(side) or 0) > 0]
    if len(on_slot) != 1:
      continue
    line = lines[on_slot[0]]
    if not is_kronor_currency(line.get("currency")) or line.get("amount_in_currency") is not None:
      continue
    if out is lines:
      out = [*lines]
    out[on_slot[0]] = {**line, "currency": c["currency"], "amount_in_currency": abs(c["amount"])}
  return out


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


async def build_invoice_journal_entry_input(
  session: AsyncSession,
  company_id: UUID | str,
  invoice: Mapping[str, Any],
  entity_type: str,
  customer_name: str | None = None,
  options: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
  """buildInvoiceJournalEntryInput: the verifikat create_invoice_journal_entry would post, without posting it (the
  fiscal-period lookup is the only read). None when no open period covers invoice_date. `options` carries the TS's
  descriptionPrefix / numberOverride / customLines (user-edited rows booked verbatim, generation skipped)."""
  opts = options or {}
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, invoice["invoice_date"])
  if not fiscal_period_id:
    log.warning("No open fiscal period found for invoice date:", invoiceDate=invoice["invoice_date"])
    return None

  number_override = opts.get("numberOverride")
  prefix = opts.get("descriptionPrefix")
  description = build_invoice_description(
    prefix if prefix is not None else "Kundfaktura",
    number_override if number_override is not None else invoice.get("invoice_number"),
    customer_name,
    str(invoice["id"]),
  )
  custom_lines = opts.get("customLines")
  lines = list(custom_lines) if custom_lines else build_invoice_registration_lines(invoice, entity_type, number_override)
  return {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": invoice["invoice_date"],
    "description": description,
    "source_type": "invoice_created",
    "source_id": str(invoice["id"]),
    "lines": lines,
  }


async def create_invoice_journal_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: Mapping[str, Any],
  entity_type: str = "enskild_firma",
  customer_name: str | None = None,
  options: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
  """createInvoiceJournalEntry: the registration verifikat of an issued invoice (Dr 1510 / Dr 1513 / Cr 30xx /
  Cr 26xx, mixed rates per item), booked through the engine. None when no open period covers invoice_date."""
  input_ = await build_invoice_journal_entry_input(session, company_id, invoice, entity_type, customer_name, options)
  if not input_:
    return None
  return await engine.create_journal_entry(session, company_id, user_id, input_)


async def create_credit_note_journal_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  credit_note: Mapping[str, Any],
  entity_type: str = "enskild_firma",
  customer_name: str | None = None,
  original_voucher_ref: str | None = None,
) -> dict[str, Any] | None:
  """createCreditNoteJournalEntry: the reversed registration verifikat of a credit note; `original_voucher_ref`
  ("A-42") is named in the description (BFL 5 kap. 5 §). None when no open period covers its date."""
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, credit_note["invoice_date"])
  if not fiscal_period_id:
    log.warning("No open fiscal period found for credit note date:", invoiceDate=credit_note["invoice_date"])
    return None

  lines = build_credit_note_lines(credit_note, entity_type, original_voucher_ref)
  base_description = build_invoice_description("Kreditfaktura", credit_note.get("invoice_number"), customer_name, str(credit_note["id"]))
  input_ = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": credit_note["invoice_date"],
    "description": f"{base_description} (avser verifikation {original_voucher_ref})" if original_voucher_ref else base_description,
    "source_type": "credit_note",
    "source_id": str(credit_note["id"]),
    "lines": lines,
  }
  return await engine.create_journal_entry(session, company_id, user_id, input_)


async def create_invoice_cash_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: Mapping[str, Any],
  payment_date: str,
  entity_type: str = "enskild_firma",
  customer_name: str | None = None,
  settlement_account_number: str = "1930",
  bank_transaction: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
  """createInvoiceCashEntry: the kontantmetoden verifikat of a received payment (build_invoice_cash_lines), booked in
  the open period of the payment date; with a matched SEK bank row the bank leg is what arrived and a sub-krona gap
  goes to 3740. None when no open period covers the date."""
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, payment_date)
  if not fiscal_period_id:
    log.warning("No open fiscal period found for payment date:", paymentDate=payment_date)
    return None

  built = build_invoice_cash_lines(invoice, entity_type, customer_name, settlement_account_number, invoice_cash_bank_sek(bank_transaction))
  input_: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": payment_date,
    "description": built["description"],
    "source_type": "invoice_cash_payment",
    "source_id": str(invoice["id"]),
    "lines": built["lines"],
  }
  if bank_transaction:
    input_["bank_booking_context"] = [bank_booking_context(bank_transaction, settlement_account_number)]
  return await engine.create_journal_entry(session, company_id, user_id, input_)
