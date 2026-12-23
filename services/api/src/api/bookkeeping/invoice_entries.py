"""Customer-invoice verifikat (port of lib/bookkeeping/invoice-entries.ts): the engine wrappers that book the pure
lines of api.bookkeeping.invoice_lines.

createInvoicePaymentJournalEntry was ported early by bookkeeping.api.01 (with bank-booking-context.ts's
bankBookingContext; its booksForeignAmountAsKronor and withBankLegCurrency by bookkeeping.delta.18); bookkeeping.api.06
adds createInvoiceJournalEntry, buildInvoiceJournalEntryInput, createCreditNoteJournalEntry and createInvoiceCashEntry;
bookkeeping.delta.21 brings them to f55bc8614 with buildInvoicePaymentLines, createInvoiceCashPartialEntry and
checkPriorCashRecognition. The TS re-exports of invoice-accounts.ts and invoice-lines.ts are kept as re-exports here.

The entries go through the posting port, which hands the engine the input unchanged and, while POSTING_EVENTS is on,
records the business event first. The doors' `posting` callback says what the door saw; it is read only then.
"""

import math
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, posting_port
from api.bookkeeping.accrued_cost_guard import assert_accrued_income_lines_bookable
from api.bookkeeping.invoice_business_events import (
  InvoicePaymentLineFacts,
  credit_note_business_event,
  invoice_payment_business_event,
  invoice_registration_business_event,
)
from api.bookkeeping.invoice_lines import INVOICE_FX_RATE_MISSING as INVOICE_FX_RATE_MISSING
from api.bookkeeping.invoice_lines import InvoiceFxRateMissingError as InvoiceFxRateMissingError
from api.bookkeeping.invoice_lines import (
  build_credit_note_lines,
  build_invoice_registration_lines,
  credit_note_deduction_split,
  installment_output_vat,
  invoice_cash_bank_sek,
  split_deduction_share,
)
from api.bookkeeping.invoice_lines import build_invoice_cash_lines as build_invoice_cash_lines
from api.bookkeeping.invoice_lines import build_invoice_cash_partial_lines as build_invoice_cash_partial_lines
from api.bookkeeping.invoice_lines import build_invoice_description as build_invoice_description
from api.bookkeeping.invoice_lines import header_to_sek_or_throw as header_to_sek_or_throw
from api.bookkeeping.ledger_carried_sek import cleared_sek, stated_settlement
from api.bookkeeping.ore_rounding import fx_difference_line, ore_rounding_line, ore_settlement_residual
from api.bookkeeping.service import get_output_vat_account as get_output_vat_account
from api.bookkeeping.service import get_revenue_account as get_revenue_account
from api.currency.currency_utils import is_kronor_currency, resolve_sek_amount_or_null
from api.dimensions import service as dimensions
from api.money import ORE_TOLERANCE, Number, equal_ore, round_ore, sum_ore, to_double

log = structlog.get_logger("invoice-entries")

type Posting = Callable[[], Mapping[str, Any]]
"""What a door saw (its link basis, the debt a payment settles), for the posting port's business event."""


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


def _invoice_outstanding_amount(invoice: Mapping[str, Any]) -> Decimal:
  """What the payment settles: remaining_amount when it is maintained (> 0), else total less prior payments less the
  ROT/RUT share that was never the customer's (a reclaimed deduction is theirs again)."""
  remaining = invoice.get("remaining_amount")
  if _number(remaining) and to_double(remaining) > 0:
    return round_ore(remaining)
  paid = invoice.get("paid_amount") if _number(invoice.get("paid_amount")) else 0
  deduction = invoice.get("deduction_total") if _number(invoice.get("deduction_total")) else 0
  reclaimed = invoice.get("deduction_reclaimed_total") if _number(invoice.get("deduction_reclaimed_total")) else 0
  return round_ore(to_double(invoice["total"]) - to_double(paid) - to_double(deduction) + to_double(reclaimed))


def build_invoice_payment_lines(
  invoice: Mapping[str, Any],
  customer_name: str | None,
  settlement_account_number: str,
  exchange_rate_difference: Number | None = None,
  payment_amount: Number | None = None,
) -> dict[str, Any]:
  """buildInvoicePaymentLines: {description, lines} of the payment verifikat create_invoice_payment_journal_entry posts,
  pure so a preview shows what the mark-paid doors book: the settlement account debited and 1510 credited for what is
  still outstanding (net of the ROT/RUT share), or the partial `payment_amount`.

  invoice["carried_sek"] is what 1510 carries when the caller read it: a foreign invoice clears exactly that, so
  nothing is stranded on a paid invoice. An exchange-rate difference is measured from the rate: the bank takes that
  figure plus the difference and the gap to what 1510 gives up is the 3960/7960 line (stated_settlement).
  Raises InvoiceFxRateMissingError for a foreign amount without a rate."""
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
    sek_at_rate = header_to_sek_or_throw(payment_amount, None, currency_, rate)
  elif settles_full_total:
    sek_at_rate = header_to_sek_or_throw(invoice["total"], invoice.get("total_sek"), currency_, rate)
  else:
    sek_at_rate = header_to_sek_or_throw(outstanding, None, currency_, rate)

  # A SEK invoice carries a ledger figure only when its issue verifikat booked the öresavrundning: the settlement of
  # the whole remainder clears that figure, while a kronor part payment clears its own kronor, never a share of it.
  settled = payment_amount if payment_amount is not None else outstanding
  carried = invoice.get("carried_sek")
  kronor = is_kronor_currency(currency_)
  kronor_part = is_partial and kronor and to_double(settled) < to_double(outstanding) - float(ORE_TOLERANCE)
  clears_carried = carried is not None and not kronor_part
  cleared: Number = cleared_sek(amount=settled, remaining=outstanding, carried=carried, rate=rate if rate is not None else 0) if clears_carried else sek_at_rate

  # A kronor remainder in whole kronor while 1510 still carries the issue's öre has nothing to round: the customer pays
  # the kronor left, 1510 gives up what it carries and 3740 takes the gap, only inside the öre band. A remainder with
  # öre keeps the rounded figure 1510 carries on the bank.
  settled_kronor = round_ore(settled)
  issue_ore = Decimal(0)
  if clears_carried and kronor and not exchange_rate_difference and settled_kronor == settled_kronor.to_integral_value():
    issue_ore = ore_settlement_residual(cleared, settled)
  if issue_ore != 0:
    bank_sek, gain_sek = settled_kronor, Decimal(0)
  else:
    bank_sek, gain_sek = stated_settlement(cleared=cleared, sek_at_rate=sek_at_rate, difference=None if is_partial else exchange_rate_difference)

  lines: list[dict[str, Any]] = [
    {"account_number": settlement_account_number, "debit_amount": bank_sek, "credit_amount": 0, "line_description": desc},
    {"account_number": "1510", "debit_amount": 0, "credit_amount": round_ore(cleared), "line_description": desc},
  ]
  if gain_sek != 0:
    lines.append(dict(fx_difference_line(gain_sek)))
  if issue_ore != 0:
    lines.append(dict(ore_rounding_line(issue_ore, "customer")))
  if default_dimensions:
    for line in lines:
      line["dimensions"] = dict(default_dimensions)
  return {"description": desc, "lines": lines}


async def create_invoice_payment_journal_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: Mapping[str, Any],
  payment_date: str,
  exchange_rate_difference: Number | None,
  customer_name: str | None,
  payment_amount: Number | None,
  settlement_account_number: str,
  bank_transaction: dict[str, Any] | None = None,
  posting: Posting | None = None,
) -> dict[str, Any] | None:
  """createInvoicePaymentJournalEntry: the lines of build_invoice_payment_lines, booked in the open period of the payment
  date. `settlement_account_number` is the debit side: the bank, or e.g. 1686 when a Stripe payment settles into the
  PSP balance. None when no open fiscal period covers the date."""
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, payment_date)
  if not fiscal_period_id:
    log.warning("No open fiscal period found for payment date:", paymentDate=payment_date)
    return None

  built = build_invoice_payment_lines(invoice, customer_name, settlement_account_number, exchange_rate_difference, payment_amount)
  input_: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": payment_date,
    "description": built["description"],
    "source_type": "invoice_paid",
    "source_id": str(invoice["id"]),
    "lines": built["lines"],
  }
  if bank_transaction:
    input_["bank_booking_context"] = [bank_booking_context(bank_transaction, settlement_account_number)]
  return await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: invoice_payment_business_event(
      invoice,
      input_,
      InvoicePaymentLineFacts(payment_account=settlement_account_number, generated=True, bank_line=bool(bank_transaction)),
      posting() if posting else None,
    ),
    input_=input_,
  )


async def build_invoice_journal_entry_input(
  session: AsyncSession,
  company_id: UUID | str,
  invoice: Mapping[str, Any],
  entity_type: str,
  customer_name: str | None = None,
  options: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
  """buildInvoiceJournalEntryInput: the verifikat create_invoice_journal_entry would post, without posting it (the
  fiscal-period lookup and, for an upplupen intäkt on 17xx, the lock state of its month-ends are the only reads). None
  when no open period covers invoice_date. `options` carries the TS's descriptionPrefix / numberOverride / customLines
  (user-edited rows booked verbatim, generation skipped)."""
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
  if custom_lines:
    lines = list(custom_lines)
  else:
    # An upplupen intäkt (17xx line, #62) books its months right after this entry: refuse before the 17xx credit exists
    # when one of those months cannot take its entry. User-edited lines book as reviewed and get no schedule.
    await assert_accrued_income_lines_bookable(session, company_id, str(invoice["invoice_date"]), invoice.get("items") or [])
    lines = build_invoice_registration_lines(invoice, entity_type, number_override)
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
  Cr 26xx, mixed rates per item), booked through the engine. None when no open period covers invoice_date.
  options.posting is what the door saw (the module docstring)."""
  input_ = await build_invoice_journal_entry_input(session, company_id, invoice, entity_type, customer_name, options)
  if not input_:
    return None
  door_posting: Posting | None = (options or {}).get("posting")
  user_edited_lines = bool((options or {}).get("customLines"))
  return await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: invoice_registration_business_event(invoice, door_posting() if door_posting else None, user_edited_lines=user_edited_lines),
    input_=input_,
  )


async def create_credit_note_journal_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  credit_note: Mapping[str, Any],
  entity_type: str = "enskild_firma",
  customer_name: str | None = None,
  original_voucher_ref: str | None = None,
  posting: Posting | None = None,
  options: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
  """createCreditNoteJournalEntry: the reversed registration verifikat of a credit note; `original_voucher_ref`
  ("A-42") is named in the description (BFL 5 kap. 5 §). options.deductionBookedSek: see build_credit_note_lines. None
  when no open period covers its date."""
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, credit_note["invoice_date"])
  if not fiscal_period_id:
    log.warning("No open fiscal period found for credit note date:", invoiceDate=credit_note["invoice_date"])
    return None

  lines = build_credit_note_lines(credit_note, entity_type, original_voucher_ref, options)
  # A credit of part of the share (the customer's, and what a payout booked) takes back only that moms.
  part_of_share = credit_note_deduction_split(credit_note, (options or {}).get("deductionBookedSek")) is not None
  base_description = build_invoice_description("Kreditfaktura", credit_note.get("invoice_number"), customer_name, str(credit_note["id"]))
  input_ = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": credit_note["invoice_date"],
    "description": f"{base_description} (avser verifikation {original_voucher_ref})" if original_voucher_ref else base_description,
    "source_type": "credit_note",
    "source_id": str(credit_note["id"]),
    "lines": lines,
  }

  def event() -> dict[str, Any]:
    vat = abs(installment_output_vat(lines))
    return credit_note_business_event(
      {**credit_note, "vat_amount": vat, "vat_amount_sek": vat} if part_of_share else credit_note, posting() if posting else None
    )

  return await posting_port.post_journal_entry(session, company_id, user_id, event=event, input_=input_)


async def create_invoice_cash_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice: Mapping[str, Any],
  payment_date: str,
  entity_type: str,
  customer_name: str | None,
  settlement_account_number: str,
  bank_transaction: dict[str, Any] | None = None,
  overpayment_account: str | None = None,
  posting: Posting | None = None,
  options: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
  """createInvoiceCashEntry: the kontantmetoden verifikat of a received payment (build_invoice_cash_lines), booked in
  the open period of the payment date; with a matched SEK bank row the bank leg is what arrived and a sub-krona gap
  goes to 3740. The mark-paid doors pass no row and book the customer share. `overpayment_account`,
  options.feeAccount and options.deferDeductionShare (only a kontantmetod company passes true): see
  build_invoice_cash_lines. None when no open period covers the date."""
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, payment_date)
  if not fiscal_period_id:
    log.warning("No open fiscal period found for payment date:", paymentDate=payment_date)
    return None

  built = build_invoice_cash_lines(
    invoice, entity_type, customer_name, settlement_account_number, invoice_cash_bank_sek(bank_transaction), overpayment_account, options
  )
  # Bokslutsmetoden's first step books only the moms of the customer's share: the event states that.
  two_steps = bool((options or {}).get("deferDeductionShare")) and split_deduction_share(invoice.get("items"), invoice.get("currency")) is not None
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

  def event() -> dict[str, Any]:
    vat = installment_output_vat(input_["lines"])
    return invoice_payment_business_event(
      {**invoice, "vat_amount": vat, "vat_amount_sek": vat} if two_steps else invoice,
      input_,
      InvoicePaymentLineFacts(payment_account=settlement_account_number, generated=True, bank_line=bool(bank_transaction)),
      posting() if posting else None,
    )

  return await posting_port.post_journal_entry(session, company_id, user_id, event=event, input_=input_)


async def create_invoice_cash_partial_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  invoice_id: UUID | str,
  installment: Mapping[str, Any],
  payment_date: str,
  posting: Posting,
) -> dict[str, Any] | None:
  """createInvoiceCashPartialEntry: book one pro-rata kontantmetoden installment, the {description, lines}
  build_invoice_cash_partial_lines produced, in the open period of the payment date. The caller builds them first (and
  checks the earlier installments with check_prior_cash_recognition), so what was checked is what gets booked. None when
  no open period covers the date."""
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, payment_date)
  if not fiscal_period_id:
    log.warning("No open fiscal period found for payment date:", paymentDate=payment_date)
    return None

  input_ = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": payment_date,
    "description": installment["description"],
    "source_type": "invoice_cash_payment",
    "source_id": str(invoice_id),
    "lines": installment["lines"],
  }

  def event() -> dict[str, Any]:
    seen = posting()
    vat = installment_output_vat(input_["lines"])
    payment_account = next((line["account_number"] for line in input_["lines"] if (line.get("debit_amount") or 0) > 0), None)
    return invoice_payment_business_event(
      {**seen["invoice"], "vat_amount": vat, "vat_amount_sek": vat},
      input_,
      InvoicePaymentLineFacts(payment_account=payment_account, generated=True, bank_line=False),
      seen.get("context"),
    )

  return await posting_port.post_journal_entry(session, company_id, user_id, event=event, input_=input_)


_UUIDS = ARRAY(PG_UUID(as_uuid=True))


async def check_prior_cash_recognition(
  session: AsyncSession, company_id: UUID | str, invoice_id: UUID | str, prior_paid: Number, recognised_before: Mapping[str, Number]
) -> dict[str, Any]:
  """checkPriorCashRecognition: whether the ledger holds exactly what the earlier installments of a never-booked
  kontantmetoden invoice should have recognised, before the next installment books on top of them.

  The pro-rata builder computes an installment from paid_amount alone, which is only right when every earlier payment was
  booked by the same rule. Some were not (an import that set paid_amount without vouchers, a voucher linked by hand, a
  batch voucher, a payment that booked the whole invoice at once), and booking on top of those would count revenue and
  moms twice, or never. So the payment rows must add up to paid_amount, each must point at a posted voucher, and those
  vouchers must carry, per revenue and moms account, exactly `recognised_before` (net credit).

  {ok: True} or {ok: False, reason, details?}: 'prior_payments_untraceable' or 'prior_payments_not_pro_rata'. The TS's
  'prior_payments_unreadable' answered a PostgREST read error, which raises here."""
  payments = (
    await session.execute(
      text("SELECT amount, journal_entry_id FROM invoice_payments WHERE company_id = :c AND invoice_id = :i"), {"c": company_id, "i": invoice_id}
    )
  ).all()
  row_total = sum_ore(payment.amount or 0 for payment in payments)
  if not equal_ore(row_total, prior_paid) or any(payment.journal_entry_id is None for payment in payments):
    return {
      "ok": False,
      "reason": "prior_payments_untraceable",
      "details": {"payment_rows_total": row_total, "paid_amount": round_ore(prior_paid)},
    }

  entry_ids = list({payment.journal_entry_id for payment in payments})
  posted = (
    await session.execute(
      text("SELECT count(*) FROM journal_entries WHERE company_id = :c AND id = ANY(:ids) AND status = 'posted'").bindparams(bindparam("ids", type_=_UUIDS)),
      {"c": company_id, "ids": entry_ids},
    )
  ).scalar_one()
  if posted != len(entry_ids):
    return {"ok": False, "reason": "prior_payments_untraceable"}

  lines = await session.execute(
    text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = ANY(:ids)").bindparams(
      bindparam("ids", type_=_UUIDS)
    ),
    {"ids": entry_ids},
  )
  booked: dict[str, Decimal] = {}
  for line in lines:
    if line.account_number in recognised_before:
      booked[line.account_number] = booked.get(line.account_number, Decimal(0)) + (line.credit_amount or 0) - (line.debit_amount or 0)

  mismatches = [
    {"account": account, "expected": expected, "booked": booked.get(account, Decimal(0))}
    # A JS object lists its integer-like keys in ascending order.
    for account, expected in sorted(recognised_before.items(), key=lambda item: int(item[0]))
    if not equal_ore(booked.get(account, Decimal(0)), expected)
  ]
  if mismatches:
    return {"ok": False, "reason": "prior_payments_not_pro_rata", "details": {"accounts": mismatches}}
  return {"ok": True}
