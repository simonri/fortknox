"""Supplier-invoice verifikat generators (port of lib/bookkeeping/supplier-invoice-entries.ts, at f55bc8614).

The registration verifikat (createSupplierInvoiceRegistrationEntry / buildSupplierInvoiceRegistrationEntryInput), the
payment verifikat under faktureringsmetoden (buildSupplierInvoicePaymentLines, createSupplierInvoicePaymentEntry) and
under kontantmetoden (buildSupplierInvoiceCashLines, createSupplierInvoiceCashEntry), the privately-paid (utlägg)
kontering (buildSupplierInvoicePrivatelyPaidLines, largestExpenseAccount) and the supplier credit note
(createSupplierCreditNoteEntry, assertSupplierCreditNoteRowsMatchPayable). The row lines and grouping helpers are
supplier_invoice_registration_lines; SI_FX_RATE_MISSING, SupplierInvoiceFxRateMissingError and to_sek_or_throw are
re-exported from it.

The entries go through the posting port, which hands the engine the input unchanged and, while POSTING_EVENTS is on,
records the business event first. The doors' `posting` callback says what the door saw; it is read only then.

The arithmetic is the TS's, in doubles (plain left-to-right sums); line amounts leave as Decimal (the double's shortest
digits), as invoice_lines does. Invoices and items are the rows as dicts; the engine and the momskoder read are called
through their modules. A line whose TS `dimensions` was undefined carries `dimensions: None`.
"""

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import chart_vat_treatments, engine, posting_port
from api.bookkeeping.accrued_cost_guard import assert_accrued_cost_lines_bookable
from api.bookkeeping.booking_mode import supplier_invoice_registration_date
from api.bookkeeping.invoice_entries import bank_booking_context
from api.bookkeeping.line_side import credit_natural, debit_natural
from api.bookkeeping.ore_rounding import fx_difference_line
from api.bookkeeping.slp_lines import is_slp_pension_account
from api.bookkeeping.supplier_invoice_business_events import (
  supplier_credit_note_business_event,
  supplier_invoice_payment_business_event,
  supplier_invoice_registration_business_event,
)
from api.bookkeeping.supplier_invoice_description import build_supplier_description, supplier_invoice_reference
from api.bookkeeping.supplier_invoice_line_totals import supplier_invoice_totals_tolerance
from api.bookkeeping.supplier_invoice_registration_lines import SI_FX_RATE_MISSING as SI_FX_RATE_MISSING
from api.bookkeeping.supplier_invoice_registration_lines import (
  ChartVatTreatments,
  group_expense_buckets,
  group_reverse_charge_by_rate,
  group_vat_by_rate,
  input_vat_lines,
  is_supplier_invoice_reverse_charge,
  items_have_vat,
  reverse_charge_lines,
  side_sums,
  slp_base_sek,
  slp_pair_lines,
  supplier_invoice_registration_lines,
  supplier_invoice_row_lines,
)
from api.bookkeeping.supplier_invoice_registration_lines import SupplierInvoiceFxRateMissingError as SupplierInvoiceFxRateMissingError
from api.bookkeeping.supplier_invoice_registration_lines import to_sek_or_throw as to_sek_or_throw
from api.bookkeeping.supplier_payment_lines import (
  add_supplier_bank_fee_line,
  build_supplier_payment_clearing_lines,
  resolve_supplier_cash_settlement,
  supplier_ore_rounding_line,
)
from api.common.js_json import js_number
from api.currency.currency_utils import build_currency_metadata, is_ledger_currency
from api.dimensions import service as dimensions
from api.money import from_double, js_math_round, round_ore, round_ore_double, to_double

log = structlog.get_logger("supplier-invoice-entries")

type Posting = Callable[[], Mapping[str, Any]]
"""What a door saw (its link basis, the inbox item, the debt settled), for the posting port's business event."""

_CREDIT_NOTE_PAYABLE_TOLERANCE_FLOOR_SEK = 1.0
"""The least a credit note's tolerance ever is, in SEK: the rows are compared in SEK, where each cost bucket and moms
group of a foreign invoice is rounded to the öre on its own."""


class SupplierCreditNoteRowsMismatchError(Exception):
  """Raised, before anything is posted, when a credit note built from the original's rows would move 244x by another
  amount than the original's payable: the rows do not add up to their invoice. Posting it would leave 2440 off by the
  difference while the reskontra shows nothing left."""

  def __init__(self, rows_payable_sek: float, invoice_payable_sek: float) -> None:
    rows, payable = js_number(rows_payable_sek), js_number(invoice_payable_sek)
    mismatch = f"The invoice's rows reverse {rows} SEK on 244x, but the invoice's payable is {payable} SEK"
    super().__init__(f"{mismatch}; refusing to post a credit note that does not match it.")
    self.rows_payable_sek = rows_payable_sek
    self.invoice_payable_sek = invoice_payable_sek
    self.name = "SupplierCreditNoteRowsMismatchError"


def _d(value: Any) -> float:
  return 0.0 if value is None else to_double(value)


def _r2(value: float) -> float:
  """`Math.round(x * 100) / 100` in doubles."""
  return js_math_round(value * 100) / 100


def _js_str(value: Any) -> str:
  """`${value}`."""
  return js_number(value) if isinstance(value, float) else str(value)


def _credit_note_payable_tolerance_sek(invoice: Mapping[str, Any], line_count: int) -> float:
  """creditNotePayableToleranceSek: how far a credit note's reversal of the rows may sit from the invoice's payable: what
  the registration accepts between a document total and its lines, at the invoice's rate, never under the floor."""
  exchange_rate = _d(invoice.get("exchange_rate"))
  rate = exchange_rate if invoice.get("currency") != "SEK" and exchange_rate > 0 else 1.0
  return max(_CREDIT_NOTE_PAYABLE_TOLERANCE_FLOOR_SEK, supplier_invoice_totals_tolerance(line_count) * rate)


async def create_supplier_invoice_registration_entry(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  invoice: Mapping[str, Any],
  items: Sequence[Mapping[str, Any]],
  supplier_type: str,
  supplier_name: str | None = None,
  posting: Posting | None = None,
) -> dict[str, Any] | None:
  """createSupplierInvoiceRegistrationEntry: the verifikat of a supplier invoice registered under
  faktureringsmetoden (source_type supplier_invoice_registered). None when no open period covers the registration date.

    Domestic:        D 5xxx/6xxx per item account / D 2641 per rate / K 2440 total incl. VAT
    Reverse charge:  D 5xxx/6xxx / D 2645|2647 and K 26x4 per rate (fiktiv moms) / basis pairs / K 2440
    Exempt / export: D 5xxx/6xxx gross / K 2440 gross (no 2641 at all)
  """
  input_ = await build_supplier_invoice_registration_entry_input(session, company_id, invoice, items, supplier_type, supplier_name)
  if not input_:
    return None
  return await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: supplier_invoice_registration_business_event(invoice, posting() if posting else None),
    input_=input_,
  )


async def build_supplier_invoice_registration_entry_input(
  session: AsyncSession,
  company_id: Any,
  invoice: Mapping[str, Any],
  items: Sequence[Mapping[str, Any]],
  supplier_type: str,
  supplier_name: str | None = None,
) -> dict[str, Any] | None:
  """buildSupplierInvoiceRegistrationEntryInput: the registration verifikat create_supplier_invoice_registration_entry
  would post, without posting it (the deferred "Bokför" dry run previews these lines). Reads the fiscal period, a
  reverse-charge invoice's momskoder and the lock state of an upplupen kostnad's month-ends. None when no open period
  covers the registration date; raises SupplierInvoiceFxRateMissingError, AccruedCostPeriodInvalidError and
  AccruedCostPeriodLockedError as the committing path does."""
  # The invoice date, or for an EU goods acquisition at the latest the 15th of the month after its delivery (ML 7 kap.
  # 26 and 40 §§).
  entry_date = supplier_invoice_registration_date(invoice, supplier_type)
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, entry_date)
  if not fiscal_period_id:
    log.warning("No open fiscal period found for registration date:", entryDate=entry_date)
    return None

  # An upplupen kostnad (29xx line) books its months right after this registration: refuse before the 29xx debit exists
  # when one of those months cannot take its entry.
  await assert_accrued_cost_lines_bookable(session, company_id, invoice["invoice_date"], items)

  # A self-billing invoice is ours, issued in the supplier's name (crm#1367), under the number from our series.
  desc = build_supplier_description(
    "Självfaktura" if invoice.get("is_self_billed") else "Leverantörsfaktura",
    invoice.get("supplier_invoice_number"),
    supplier_name,
    f"(ankomstnr {_js_str(invoice['arrival_number'])})",
  )
  chart = await _chart_for_row_lines(session, company_id, invoice, supplier_type)
  return {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": entry_date,
    "description": desc,
    "source_type": "supplier_invoice_registered",
    "source_id": invoice["id"],
    "lines": supplier_invoice_registration_lines(invoice, items, supplier_type, desc, chart),
  }


async def _chart_for_row_lines(session: AsyncSession, company_id: Any, invoice: Mapping[str, Any], supplier_type: str) -> ChartVatTreatments | None:
  """chartForRowLines: the company's momskoder when the invoice books omvänd skattskyldighet (the only case the row lines
  read them), else None without a read."""
  if not is_supplier_invoice_reverse_charge(invoice, supplier_type):
    return None
  return await chart_vat_treatments.fetch_chart_vat_treatments(session, company_id)


def build_supplier_invoice_payment_lines(invoice: Mapping[str, Any], options: Mapping[str, Any]) -> dict[str, Any]:
  """buildSupplierInvoicePaymentLines: the verifikat of a supplier payment under faktureringsmetoden, pure
  ({description, creditAccount, lines, oreDiffSek}).

    Debit  2440 [payment amount] / Credit 1930 [payment amount]
    with a kursdifferens: Debit 2440 [booked SEK] / Credit 1930 [SEK paid] / Credit 3960 or Debit 7960 [difference]
    SEK clearing of a matched bank row (`sekClearingDebt`): buildSupplierPaymentClearingLines (3740, 6570).

  options: paymentAmount (SEK), exchangeRateDifference?, supplierName?, paymentAccount, bankFeeSek?, sekClearingDebt?,
  apInInvoiceCurrency? (the units of a foreign invoice the 2440 leg clears)
  """
  payment_amount = _d(options["paymentAmount"])
  exchange_rate_difference = options.get("exchangeRateDifference")
  bank_fee_sek = options.get("bankFeeSek")
  sek_clearing_debt = options.get("sekClearingDebt")
  if sek_clearing_debt is not None and exchange_rate_difference:
    raise ValueError("buildSupplierInvoicePaymentLines: a SEK clearing has no exchange rate difference")
  credit_account = options["paymentAccount"]

  desc = build_supplier_description(
    "Utbetalning leverantörsfaktura", invoice.get("supplier_invoice_number"), options.get("supplierName"), f"(ankomstnr {_js_str(invoice['arrival_number'])})"
  )
  lines: list[dict[str, Any]] = []
  default_dimensions = dimensions.coerce_dimensions_bag(invoice.get("default_dimensions"))
  ore_diff_sek: Any = Decimal(0)

  if sek_clearing_debt is not None:
    clearing = build_supplier_payment_clearing_lines(
      ap_sek=sek_clearing_debt, bank_sek=payment_amount, payment_account=credit_account, bank_fee_sek=bank_fee_sek
    )
    lines.extend(clearing["lines"])
    ore_diff_sek = clearing["oreDiffSek"]
  elif exchange_rate_difference and _d(exchange_rate_difference) != 0:
    difference = _d(exchange_rate_difference)
    original_sek_amount = payment_amount
    actual_sek_paid = payment_amount - difference
    lines.append({"account_number": "2440", "debit_amount": from_double(_r2(original_sek_amount)), "credit_amount": Decimal(0), "line_description": desc})
    lines.append({"account_number": credit_account, "debit_amount": Decimal(0), "credit_amount": from_double(_r2(actual_sek_paid)), "line_description": desc})
    # Paid less than booked is a gain (Cr 3960), more a loss (Dr 7960).
    lines.append(dict(fx_difference_line(difference)))
  else:
    lines.append({"account_number": "2440", "debit_amount": from_double(_r2(payment_amount)), "credit_amount": Decimal(0), "line_description": desc})
    lines.append({"account_number": credit_account, "debit_amount": Decimal(0), "credit_amount": from_double(_r2(payment_amount)), "line_description": desc})
  # The clearing builder above books the fee itself.
  if sek_clearing_debt is None:
    add_supplier_bank_fee_line(lines, credit_account, bank_fee_sek)

  # The units of a foreign invoice the 2440 leg clears (the bank line's own figure is the engine's, from
  # bank_booking_context).
  ap_in_invoice_currency = options.get("apInInvoiceCurrency")
  if ap_in_invoice_currency is not None and not is_ledger_currency(invoice.get("currency")):
    ap_line = next((line for line in lines if line["account_number"] == "2440" and line["debit_amount"] > 0), None)
    if ap_line is not None:
      ap_line.update(build_currency_metadata(invoice.get("currency"), round_ore(ap_in_invoice_currency), invoice.get("exchange_rate")))

  if default_dimensions:
    # A copy per line: a shared bag would let one line's mutation leak into every other line.
    for line in lines:
      line["dimensions"] = dict(default_dimensions)

  return {"description": desc, "creditAccount": credit_account, "lines": lines, "oreDiffSek": ore_diff_sek}


async def create_supplier_invoice_payment_entry(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  invoice: Mapping[str, Any],
  payment_amount: Any,
  payment_date: str,
  exchange_rate_difference: Any,
  supplier_name: str | None,
  payment_account: str,
  bank_transaction: Mapping[str, Any] | None = None,
  bank_fee_sek: Any = None,
  sek_clearing_debt: Any = None,
  posting: Posting | None = None,
  ap_in_invoice_currency: Any = None,
) -> dict[str, Any] | None:
  """createSupplierInvoicePaymentEntry: the lines of build_supplier_invoice_payment_lines, booked in the open period
  of the payment date (source_type supplier_invoice_paid). None when no open period covers it."""
  built = build_supplier_invoice_payment_lines(
    invoice,
    {
      "paymentAmount": payment_amount,
      "exchangeRateDifference": exchange_rate_difference,
      "supplierName": supplier_name,
      "paymentAccount": payment_account,
      "bankFeeSek": bank_fee_sek,
      "sekClearingDebt": sek_clearing_debt,
      "apInInvoiceCurrency": ap_in_invoice_currency,
    },
  )
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, payment_date)
  if not fiscal_period_id:
    log.warning("No open fiscal period found for payment date:", paymentDate=payment_date)
    return None

  input_: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": payment_date,
    "description": built["description"],
    "source_type": "supplier_invoice_paid",
    "source_id": invoice["id"],
  }
  if bank_transaction:
    input_["bank_booking_context"] = [bank_booking_context(dict(bank_transaction), built["creditAccount"])]
  input_["lines"] = built["lines"]
  return await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: supplier_invoice_payment_business_event(
      invoice, input_, payment_account=built["creditAccount"], generated=True, bank_line=bool(bank_transaction), context=posting() if posting else None
    ),
    input_=input_,
  )


def build_supplier_invoice_cash_lines(
  invoice: Mapping[str, Any], items: Sequence[Mapping[str, Any]], supplier_type: str, options: Mapping[str, Any]
) -> dict[str, Any]:
  """buildSupplierInvoiceCashLines: the kontantmetoden payment verifikat, pure ({description, lines, bankSek,
  oreDiffSek}). The single source of the cash entry and its previews.

  Under kontantmetoden the affärshändelse is the payment: with the SEK that settled a foreign invoice the whole entry
  is translated at the implied payment-date rate, a sub-öre residual folded into the largest expense line. Reverse
  charge books the fiktiv-moms and basis pairs per rate; otherwise 2641 per rate; the SLP pair when flagged. The
  payment account carries what left the bank, a sub-krona difference on 3740 (#2852), the bank fee on 6570.
  Raises SupplierInvoiceFxRateMissingError for a foreign invoice with no usable rate.

  options: supplierName?, paymentAccount, settledBankSek?, bankFeeSek?, chartVatTreatments? (the company's momskoder,
  required for a reverse-charge invoice: read as "no momskod", an account that reports ruta 20-24 itself would get a basis
  pair beside it, crm#1096)
  """
  settled_bank_sek = options.get("settledBankSek")
  bank_fee_sek = options.get("bankFeeSek")
  credit_account = options["paymentAccount"]
  invoice_currency = invoice.get("currency")

  is_foreign = invoice_currency != "SEK"
  use_settlement_rate = settled_bank_sek is not None and _d(settled_bank_sek) > 0 and is_foreign and _d(invoice["total"]) > 0
  effective_rate = _d(settled_bank_sek) / _d(invoice["total"]) if use_settlement_rate else invoice.get("exchange_rate")

  # A number-less invoice is named by its ankomstnummer, so the verifikat still identifies it (BFL 5 kap 7 §).
  desc = build_supplier_description(
    "Kontantbetalning leverantörsfaktura",
    supplier_invoice_reference(invoice.get("supplier_invoice_number"), invoice.get("arrival_number")),
    options.get("supplierName"),
  )
  lines: list[dict[str, Any]] = []
  default_dimensions = dimensions.coerce_dimensions_bag(invoice.get("default_dimensions"))
  expense_lines: list[dict[str, Any]] = []

  expense_buckets = group_expense_buckets(
    items, lambda item: item["account_number"], lambda item: to_sek_or_throw(item.get("line_total"), invoice_currency, effective_rate), default_dimensions
  )
  for bucket in expense_buckets:
    line: dict[str, Any] = {
      "account_number": bucket["account"],
      **debit_natural(bucket["amount"]),
      "line_description": desc,
      "dimensions": bucket["dimensions"],
    }
    lines.append(line)
    expense_lines.append(line)

  if is_supplier_invoice_reverse_charge(invoice, supplier_type):
    chart = options.get("chartVatTreatments")
    if chart is None:
      raise ValueError("buildSupplierInvoiceCashLines: a reverse-charge invoice needs the company momskoder (fetchChartVatTreatments)")
    by_rate = group_reverse_charge_by_rate(items, chart, lambda item: item["account_number"], invoice_currency, effective_rate)
    lines.extend(reverse_charge_lines(by_rate, supplier_type, invoice.get("reverse_charge_kind"), default_dimensions))
  elif items_have_vat(items, invoice.get("vat_treatment")):
    vat_by_rate = group_vat_by_rate(items, lambda amount: to_sek_or_throw(amount, invoice_currency, effective_rate), invoice.get("vat_treatment"))
    lines.extend(input_vat_lines(vat_by_rate, desc, default_dimensions))

  # SLP: the self-balancing 7533 D / 2514 K pair at the effective rate; the payment-account credit is untouched.
  lines.extend(slp_pair_lines(slp_base_sek(items, invoice_currency, effective_rate), default_dimensions))

  # Öresavrundning of a foreign invoice at the payment-date rate: fold the per-line rounding residual (at most a
  # krona) into the largest expense line so the payment-account credit is the SEK that left the bank.
  if use_settlement_rate and expense_lines:
    debit_sum, credit_sum = side_sums(lines)
    provisional_credit = round_ore_double(debit_sum - credit_sum)
    residual = round_ore_double(_d(settled_bank_sek) - provisional_credit)
    if residual != 0 and abs(residual) <= 1:
      target = expense_lines[0]
      for candidate in expense_lines[1:]:
        if _d(candidate["debit_amount"]) >= _d(target["debit_amount"]):
          target = candidate
      target["debit_amount"] = from_double(round_ore_double(_d(target["debit_amount"]) + residual))

  total_debits, total_credits = side_sums(lines)
  settlement = resolve_supplier_cash_settlement(invoice=invoice, owed_sek=total_debits - total_credits, known_bank_sek=None if is_foreign else settled_bank_sek)
  lines.append(
    {
      "account_number": credit_account,
      **credit_natural(settlement["bankSek"] if settlement["oreDiffSek"] != 0 else from_double(total_debits - total_credits)),
      "line_description": desc,
      "dimensions": default_dimensions,
    }
  )
  if settlement["oreDiffSek"] != 0:
    lines.append({**supplier_ore_rounding_line(settlement["oreDiffSek"]), "dimensions": default_dimensions})
  # The fee is part of this invoice's payment: it carries the same bag.
  add_supplier_bank_fee_line(lines, credit_account, bank_fee_sek, default_dimensions)

  return {"description": desc, "lines": lines, "bankSek": settlement["bankSek"], "oreDiffSek": settlement["oreDiffSek"]}


async def create_supplier_invoice_cash_entry(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  invoice: Mapping[str, Any],
  items: Sequence[Mapping[str, Any]],
  payment_date: str,
  supplier_type: str,
  supplier_name: str | None,
  payment_account: str,
  settled_bank_sek: Any = None,
  bank_transaction: Mapping[str, Any] | None = None,
  bank_fee_sek: Any = None,
  posting: Posting | None = None,
) -> dict[str, Any] | None:
  """createSupplierInvoiceCashEntry: the kontantmetoden payment verifikat (source_type supplier_invoice_cash_payment),
  lines from build_supplier_invoice_cash_lines. None when no open period covers the payment date."""
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, payment_date)
  if not fiscal_period_id:
    log.warning("No open fiscal period found for payment date:", paymentDate=payment_date)
    return None

  built = build_supplier_invoice_cash_lines(
    invoice,
    items,
    supplier_type,
    {
      "supplierName": supplier_name,
      "paymentAccount": payment_account,
      "settledBankSek": settled_bank_sek,
      "bankFeeSek": bank_fee_sek,
      "chartVatTreatments": await chart_vat_treatments.fetch_chart_vat_treatments(session, company_id) if invoice.get("reverse_charge") else None,
    },
  )
  input_: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": payment_date,
    "description": built["description"],
    "source_type": "supplier_invoice_cash_payment",
    "source_id": invoice["id"],
  }
  if bank_transaction:
    input_["bank_booking_context"] = [bank_booking_context(dict(bank_transaction), payment_account)]
  input_["lines"] = built["lines"]
  return await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: supplier_invoice_payment_business_event(
      invoice, input_, payment_account=payment_account, generated=True, bank_line=bool(bank_transaction), context=posting() if posting else None
    ),
    input_=input_,
  )


def build_supplier_invoice_privately_paid_lines(
  invoice: Mapping[str, Any],
  items: Sequence[Mapping[str, Any]],
  liability_account: str,
  description: str,
  options: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
  """buildSupplierInvoicePrivatelyPaidLines: the kontering of a supplier invoice someone paid out of their own pocket
  (utlägg), as custom lines for the expense-claims writer. The AP leg is bypassed: the lines book straight against the
  person's liability account.

    D 5xxx/6xxx per (account, dimensions) [line_total] / D 2641 per rate / K 2893|2018|2820 [total incl. VAT]

  Amounts stay in the invoice currency (the claims service converts every line at the claim rate). Who paid does not
  change who owes the moms (crm#1377): a reverse-charge invoice books the sets the registration books in place of 2641,
  and the liability is the net the person paid.

  options: supplierType?, chartVatTreatments? (the company's momskoder, required for a reverse-charge invoice)
  """
  options = options or {}
  lines: list[dict[str, Any]] = []
  default_dimensions = dimensions.coerce_dimensions_bag(invoice.get("default_dimensions"))

  # Expense accounts per (account, dimensions); a bucket netting below zero becomes a credit, an empty one is dropped.
  expense_buckets = group_expense_buckets(items, lambda item: item["account_number"], lambda item: _d(item.get("line_total")), default_dimensions)
  for bucket in expense_buckets:
    amount = round_ore_double(bucket["amount"])
    if amount == 0:
      continue
    lines.append({"account_number": bucket["account"], **debit_natural(amount), "line_description": description, "dimensions": bucket["dimensions"]})

  if is_supplier_invoice_reverse_charge(invoice, options.get("supplierType")):
    chart = options.get("chartVatTreatments")
    if chart is None:
      raise ValueError("buildSupplierInvoicePrivatelyPaidLines: a reverse-charge invoice needs the company momskoder (fetchChartVatTreatments)")
    # Rate 1 keeps the amounts in the invoice currency, as the cost lines above.
    by_rate = group_reverse_charge_by_rate(items, chart, lambda item: item["account_number"], invoice.get("currency"), 1)
    lines.extend(reverse_charge_lines(by_rate, options.get("supplierType"), invoice.get("reverse_charge_kind"), default_dimensions))
  elif items_have_vat(items, invoice.get("vat_treatment")):
    lines.extend(input_vat_lines(group_vat_by_rate(items, lambda amount: amount, invoice.get("vat_treatment")), description, default_dimensions))

  # SLP: the self-balancing pair; generateSlpLines is pure arithmetic, so the invoice-currency base is fine.
  slp_base = 0.0
  for item in items:
    if item.get("apply_slp") is True and is_slp_pension_account(item["account_number"]):
      slp_base += _d(item.get("line_total"))
  lines.extend(slp_pair_lines(slp_base, default_dimensions))

  # Credit the person's liability, the balance guarantee (existing credits subtracted).
  total_debits, total_credits = side_sums(lines)
  lines.append(
    {"account_number": liability_account, **credit_natural(total_debits - total_credits), "line_description": description, "dimensions": default_dimensions}
  )
  return lines


def largest_expense_account(items: Sequence[Mapping[str, Any]]) -> str:
  """largestExpenseAccount: the account of the largest cost line by magnitude (first line on a tie), the one account
  expense_claims.expense_account records for a supplier invoice paid privately; '' for no items."""
  best: Mapping[str, Any] | None = None
  for item in items:
    if best is None or abs(_d(item.get("line_total"))) > abs(_d(best.get("line_total"))):
      best = item
  account = best.get("account_number") if best is not None else None
  return account if account is not None else ""


async def create_supplier_credit_note_entry(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  credit_note: Mapping[str, Any],
  items: Sequence[Mapping[str, Any]],
  supplier_type: str,
  supplier_name: str | None = None,
  invoice_payable_sek: Any = None,
  posting: Posting | None = None,
) -> dict[str, Any] | None:
  """createSupplierCreditNoteEntry: the original's registration turned around (source_type supplier_credit_note): every
  line it books for the same rows, on the other side, so the original and a full credit note net to zero on every account
  and dimension cell, 2440 included.

    D 2440 [what the registration credited] / K 5xxx/6xxx per (account, dimensions) / K 2641 per rate, or the
    reverse-charge sets and the SLP pair turned around. A row the original books as a credit is debited here.

  `items` are the ORIGINAL invoice's, signed as the original books them; the credit note's own default bag rides the
  2440, moms and reverse-charge lines. `invoice_payable_sek` is what the original owes in SEK (its total_sek): when
  given, lines that would move 244x by another amount raise SupplierCreditNoteRowsMismatchError and nothing is posted.
  None when no open period covers invoice_date.
  """
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, credit_note["invoice_date"])
  if not fiscal_period_id:
    log.warning("No open fiscal period found for credit note date:", invoiceDate=credit_note["invoice_date"])
    return None

  desc = build_supplier_description(
    "Kreditfaktura leverantör", credit_note.get("supplier_invoice_number"), supplier_name, f"(ankomstnr {_js_str(credit_note['arrival_number'])})"
  )
  lines = await _build_supplier_credit_note_lines(session, company_id, credit_note, items, supplier_type, desc, invoice_payable_sek)
  input_ = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": credit_note["invoice_date"],
    "description": desc,
    "source_type": "supplier_credit_note",
    "source_id": credit_note["id"],
    "lines": lines,
  }
  return await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: supplier_credit_note_business_event(credit_note, posting() if posting else None),
    input_=input_,
  )


async def assert_supplier_credit_note_rows_match_payable(
  session: AsyncSession, company_id: Any, original: Mapping[str, Any], items: Sequence[Mapping[str, Any]], supplier_type: str, invoice_payable_sek: Any
) -> None:
  """assertSupplierCreditNoteRowsMatchPayable: the rule create_supplier_credit_note_entry holds a credit note to, asked
  before there is one, over the same lines: raises SupplierCreditNoteRowsMismatchError when the reversal of `items` does
  not move 244x by `invoice_payable_sek`. Nothing is posted or written."""
  await _build_supplier_credit_note_lines(session, company_id, original, items, supplier_type, "", invoice_payable_sek)


async def _build_supplier_credit_note_lines(
  session: AsyncSession,
  company_id: Any,
  header: Mapping[str, Any],
  items: Sequence[Mapping[str, Any]],
  supplier_type: str,
  desc: str,
  invoice_payable_sek: Any,
) -> list[dict[str, Any]]:
  """buildSupplierCreditNoteLines: the lines of a supplier credit note's verifikat, with the payable rule applied.
  `header` is the credit note, or the original it is copied from (the same currency, rate, moms treatment and bag)."""
  chart = await _chart_for_row_lines(session, company_id, header, supplier_type)
  lines: list[dict[str, Any]] = [
    {**line, "debit_amount": line["credit_amount"], "credit_amount": line["debit_amount"]}
    for line in supplier_invoice_row_lines(header, items, supplier_type, desc, chart)
  ]

  # Debit 2440 first, the balance guarantee: what the registration credited (an original whose rows net below zero is
  # credited here). Rows that carry the skuld themselves (a 244x row) net to zero and need no skuld line of 0.
  total_debits, total_credits = side_sums(lines)
  if round_ore_double(total_credits - total_debits) != 0:
    skuld = {
      "account_number": "2440",
      **debit_natural(total_credits - total_debits),
      "line_description": desc,
      "dimensions": dimensions.coerce_dimensions_bag(header.get("default_dimensions")),
    }
    lines.insert(0, skuld)

  if invoice_payable_sek is not None:
    payable = to_double(invoice_payable_sek)
    rows_payable = 0.0
    for line in lines:
      if line["account_number"].startswith("244"):
        rows_payable = rows_payable + _d(line["debit_amount"]) - _d(line["credit_amount"])
    rows_payable_sek = round_ore_double(rows_payable)
    if abs(round_ore_double(rows_payable_sek - payable)) > _credit_note_payable_tolerance_sek(header, len(items)):
      raise SupplierCreditNoteRowsMismatchError(rows_payable_sek, round_ore_double(payable))

  return lines
