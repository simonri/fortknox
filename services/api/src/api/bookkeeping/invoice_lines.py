"""The pure line builders of the customer-invoice verifikat (port of lib/bookkeeping/invoice-lines.ts, with
INVOICE_FX_RATE_MISSING / InvoiceFxRateMissingError of invoice-accounts.ts).

Per-rate revenue and moms lines, the skattereduktion (1513) lines, the whole registration and credit-note entries
(build_invoice_registration_lines, build_credit_note_lines) and the whole kontantmetoden payment entry
(build_invoice_cash_lines). No engine import: api.bookkeeping.invoice_entries keeps the wrappers that book them.

The arithmetic is the TS's, in doubles: sums are plain left-to-right loops (Python's sum() of floats is compensated
and would differ by an öre, DECISIONS bookkeeping.api.05), `Math.round(x * 100) / 100` is `_r2`, and the line
amounts turn Decimal (the double's shortest digits) only on the way out.
"""

import math
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal

from api.accounts import service as currency
from api.bookkeeping import vat_entries
from api.bookkeeping.accruals_accounts import resolve_booking_account
from api.bookkeeping.gross_split import split_gross_vat, stated_vat_fits_rate, treatment_for_rate
from api.bookkeeping.line_side import credit_natural
from api.bookkeeping.ore_rounding import fx_difference_line, ore_rounding_line, ore_settlement_residual
from api.bookkeeping.overpayment import overpayment_allowed, overpayment_excess, overpayment_line
from api.bookkeeping.payment_fee import payment_fee_allowed, payment_fee_line, payment_fee_shortfall
from api.bookkeeping.service import get_output_vat_account, get_revenue_account
from api.common.js_json import js_number
from api.currency.currency_utils import is_ledger_currency
from api.dimensions import service as dimensions
from api.invoices import service as invoicing
from api.money import equal_ore, from_double, js_math_round, round_ore_double, sum_ore, to_double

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


def _r2(x: float) -> float:
  """`Math.round(x * 100) / 100` in doubles."""
  return js_math_round(x * 100) / 100


def _num(value: Any) -> float:
  return 0.0 if value is None else to_double(value)


def _d(value: Any) -> Decimal:
  return from_double(_num(value))


def _sales_vat_lines(vat_treatment: str, base_amount: float, default_dimensions: dict[str, str] | None) -> list[dict[str, Any]]:
  """generateSalesVatLines' lines with the invoice default bag, amounts as Decimals."""
  return [
    {**line, "debit_amount": _d(line["debit_amount"]), "credit_amount": _d(line["credit_amount"]), "dimensions": default_dimensions}
    for line in vat_entries.generate_sales_vat_lines(vat_treatment=vat_treatment, base_amount=base_amount, direction="sales")
  ]


def _item_to_sek_or_throw(amount: float, currency_: str | None, exchange_rate: Any) -> float:
  """itemToSekOrThrow: an item amount in SEK. An InvoiceItem has no per-item SEK column, so the rate is the only
  source; a foreign amount without one refuses (InvoiceFxRateMissingError)."""
  sek = currency.resolve_sek_amount_or_null(amount, None, currency_, exchange_rate)
  if sek is None:
    raise InvoiceFxRateMissingError(currency_ or "okänd valuta")
  return to_double(sek)


def header_to_sek_or_throw(amount: Any, amount_sek: Any, currency_: str | None, exchange_rate: Any) -> Any:
  """headerToSekOrThrow: a header amount (subtotal / vat_amount / total) in SEK, honouring its `*_sek` twin; a foreign
  amount with no SEK source at all refuses (InvoiceFxRateMissingError)."""
  sek = currency.resolve_sek_amount_or_null(amount, amount_sek, currency_, exchange_rate)
  if sek is None:
    raise InvoiceFxRateMissingError(currency_ or "okänd valuta")
  return sek


def invoice_tag(invoice: Mapping[str, Any]) -> str:
  """invoiceTag: the invoice number, else a draft tag with the first 8 characters of the id."""
  number = invoice.get("invoice_number")
  return number if number is not None else f"utkast {str(invoice['id'])[:8]}"


def build_invoice_description(prefix: str, invoice_number: str | None, counterparty_name: str | None = None, invoice_id: str | None = None) -> str:
  """buildInvoiceDescription: the event, the invoice number (or a draft tag) and the counterparty."""
  tag = invoice_number if invoice_number is not None else (f"utkast {invoice_id[:8]}" if invoice_id else None)
  tag_part = f" {tag}" if tag else ""
  return f"{prefix}{tag_part}, {counterparty_name}" if counterparty_name else f"{prefix}{tag_part}"


def _treatment_for(rate: Any, invoice_vat_treatment: str) -> str:
  if rate == 0 and invoice_vat_treatment in ("reverse_charge", "export"):
    return invoice_vat_treatment
  return invoicing.get_vat_treatment_for_rate(rate)


def generate_per_rate_lines(
  items: Sequence[Mapping[str, Any]],
  invoice_vat_treatment: str,
  entity_type: str,
  invoice_tag_text: str,
  currency_: str | None = None,
  exchange_rate: Any = None,
  *,
  defer_accruals: bool = False,
  default_dimensions: dict[str, str] | None = None,
  goods_delivery_country: str | None = None,
) -> list[dict[str, Any]]:
  """generatePerRateLines: the revenue + VAT credit lines of the items, grouped by VAT rate (first-seen order) and
  within a rate by resolved account + merged dimensions bag. The rate's rounded subtotal is the balance anchor: every
  bucket but the last rounds on its own and the last absorbs the remainder. Free-text rows are dropped. Without
  per-line rates (legacy rows) all items collapse into one revenue line at the invoice's treatment."""
  lines: list[dict[str, Any]] = []
  is_foreign = currency_ is not None and currency_ != "SEK"
  items = [item for item in items if item.get("line_type") != "text"]

  def to_sek(amount: float) -> float:
    return _item_to_sek_or_throw(amount, currency_, exchange_rate)

  has_per_line_vat = any(item.get("vat_rate") is not None for item in items)

  if not has_per_line_vat:
    revenue_account = get_revenue_account(invoice_vat_treatment, entity_type, goods_delivery_country)
    subtotal = 0.0
    for item in items:
      subtotal = subtotal + _num(item.get("line_total"))
    subtotal_sek = to_sek(subtotal)
    lines.append(
      {
        "account_number": revenue_account,
        "debit_amount": Decimal(0),
        "credit_amount": from_double(subtotal_sek),
        "line_description": f"Försäljning faktura {invoice_tag_text}",
        "dimensions": default_dimensions,
      }
    )
    total_vat = 0.0
    for item in items:
      total_vat = total_vat + (_num(item.get("vat_amount")) or 0.0)
    if total_vat > 0:
      if is_foreign:
        lines.append(
          {
            "account_number": get_output_vat_account(invoice_vat_treatment),
            "debit_amount": Decimal(0),
            "credit_amount": from_double(to_sek(total_vat)),
            "line_description": f"Utgående moms faktura {invoice_tag_text}",
            "dimensions": default_dimensions,
          }
        )
      else:
        lines.extend(_sales_vat_lines(invoice_vat_treatment, subtotal, default_dimensions))
    return lines

  # rate -> {vat_amount, buckets: key -> {account, dimensions, subtotal}} (first-seen order, as the TS Maps)
  rate_groups: dict[Any, dict[str, Any]] = {}
  for item in items:
    rate = item.get("vat_rate")
    rate = 0 if rate is None else rate
    treatment = _treatment_for(rate, invoice_vat_treatment)
    is_special = treatment in ("reverse_charge", "export")
    pl_account = (
      item["revenue_account"] if not is_special and item.get("revenue_account") else get_revenue_account(treatment, entity_type, goods_delivery_country)
    )
    account = pl_account if is_special or not defer_accruals else resolve_booking_account("revenue", item, pl_account)
    bag = dimensions.merge_dimension_bags(default_dimensions, item.get("dimensions"))
    bucket_key = f"{account}\u0000{dimensions.dimensions_bag_key(bag)}"

    group = rate_groups.setdefault(rate, {"vat_amount": 0.0, "buckets": {}})
    group["vat_amount"] = group["vat_amount"] + (_num(item.get("vat_amount")) or 0.0)
    bucket = group["buckets"].setdefault(bucket_key, {"account": account, "dimensions": bag, "subtotal": 0.0})
    bucket["subtotal"] = bucket["subtotal"] + _num(item.get("line_total"))

  for rate, group in rate_groups.items():
    treatment = _treatment_for(rate, invoice_vat_treatment)
    buckets = list(group["buckets"].values())
    rate_subtotal = 0.0
    for bucket in buckets:
      rate_subtotal = rate_subtotal + bucket["subtotal"]
    rate_subtotal_sek = _r2(to_sek(rate_subtotal))

    allocated = 0.0
    for idx, bucket in enumerate(buckets):
      is_last = idx == len(buckets) - 1
      credit = _r2(rate_subtotal_sek - allocated) if is_last else _r2(to_sek(bucket["subtotal"]))
      allocated = _r2(allocated + credit)
      # A bucket that nets below zero (rabatt, negative correction) books as a debit of the absolute value.
      lines.append(
        {
          "account_number": bucket["account"],
          **credit_natural(credit),
          "line_description": f"Försäljning faktura {invoice_tag_text}",
          "dimensions": bucket["dimensions"],
        }
      )

    rounded_vat = _r2(to_sek(group["vat_amount"]))
    if rounded_vat != 0:
      lines.append(
        {
          "account_number": get_output_vat_account(treatment),
          **credit_natural(rounded_vat),
          "line_description": f"Utgående moms {js_number(to_double(rate))}% faktura {invoice_tag_text}",
          "dimensions": default_dimensions,
        }
      )

  return lines


def generate_rot_rut_lines(
  items: Sequence[Mapping[str, Any]],
  invoice_tag_text: str,
  currency_: str | None = None,
  exchange_rate: Any = None,
  default_dimensions: dict[str, str] | None = None,
  side: Literal["debit", "credit"] = "debit",
) -> tuple[list[dict[str, Any]], float]:
  """generateRotRutLines: one 1513 line per item flagged with a deduction_type (ROT/RUT/grön teknik), the deduction
  recomputed server-side on the net line and converted to SEK at the entry's rate; returns (lines, total SEK) so the
  caller reduces the receivable by the same total."""
  lines: list[dict[str, Any]] = []
  total_sek = 0.0
  for item in items:
    deduction_type = item.get("deduction_type")
    if not deduction_type:
      continue
    unit_price, quantity = _num(item.get("unit_price")), _num(item.get("quantity"))
    amount = to_double(
      invoicing.compute_deduction(
        {
          "unit_price": abs(unit_price) if side == "credit" else unit_price,
          "quantity": abs(quantity) if side == "credit" else quantity,
          "discount_percent": item.get("discount_percent") if item.get("discount_percent") is not None else 0,
          "deduction_type": deduction_type,
          "work_type": item.get("work_type"),
          "vat_rate": item.get("vat_rate"),
        }
      )
    )
    if amount <= 0:
      continue
    amount_sek = _r2(_item_to_sek_or_throw(amount, currency_, exchange_rate))
    if amount_sek <= 0:
      continue
    total_sek = total_sek + amount_sek
    kind = invoicing.DEDUCTION_TYPE_LABELS[deduction_type]["ledger"]
    lines.append(
      {
        "account_number": "1513",
        "debit_amount": from_double(amount_sek) if side == "debit" else Decimal(0),
        "credit_amount": from_double(amount_sek) if side == "credit" else Decimal(0),
        "line_description": f"{kind} kreditfaktura {invoice_tag_text}" if side == "credit" else f"{kind} faktura {invoice_tag_text}",
        "dimensions": dimensions.merge_dimension_bags(default_dimensions, item.get("dimensions")),
      }
    )
  return lines, _r2(total_sek)


def _net_credits(lines: Sequence[Mapping[str, Any]]) -> float:
  total = 0.0
  for line in lines:
    total = total + _num(line.get("credit_amount")) - _num(line.get("debit_amount"))
  return total


def _books_stated_vat(stated_vat: float, subtotal: float, treatment: str, currency_: str | None) -> bool:
  """booksStatedVat: whether the VAT an invoice states without per-line rates gets a moms line. The line books the
  stated figure, never a rate applied to the subtotal: per-line rounding puts the stated VAT öre away from
  subtotal x rate, the 1510 debit takes the stated total, and a recomputed line could not balance.

  A SEK invoice gets the line only when its VAT fits its one treatment. VAT under a treatment without Swedish VAT, or
  with none, or further from the treatment's rate than rounding explains would land in the wrong ruta, and the items
  that could split it are not there: it gets no line, the debit stays above the credits and the engine refuses the
  entry."""
  if not stated_vat > 0:
    return False
  if not is_ledger_currency(currency_):
    return True
  rate = to_double(vat_entries.get_vat_rate(treatment))
  return treatment_for_rate(rate) == treatment and stated_vat_fits_rate(stated_vat, subtotal, rate)


def _header_fallback_lines(
  invoice: Mapping[str, Any], entity_type: str, tag: str, default_dimensions: dict[str, str] | None, *, registration: bool
) -> list[dict[str, Any]]:
  """The no-items fallback of the registration and kontantmetoden entries: invoice-level amounts, strict conversion."""
  lines: list[dict[str, Any]] = []
  is_foreign = invoice.get("currency") != "SEK"
  lines.append(
    {
      "account_number": get_revenue_account(invoice["vat_treatment"], entity_type, invoice.get("delivery_country")),
      "debit_amount": Decimal(0),
      "credit_amount": _d(header_to_sek_or_throw(invoice["subtotal"], invoice.get("subtotal_sek"), invoice.get("currency"), invoice.get("exchange_rate"))),
      "line_description": f"Försäljning faktura {tag}",
      "dimensions": default_dimensions,
    }
  )
  # The registration keeps the previous pin's rule until bookkeeping.delta.22 lands.
  books_vat = (
    _num(invoice.get("vat_amount")) > 0
    if registration
    else _books_stated_vat(_num(invoice.get("vat_amount")), _num(invoice["subtotal"]), invoice["vat_treatment"], invoice.get("currency"))
  )
  if books_vat:
    if is_foreign or not registration:
      vat_sek = header_to_sek_or_throw(invoice["vat_amount"], invoice.get("vat_amount_sek"), invoice.get("currency"), invoice.get("exchange_rate"))
      lines.append(
        {
          "account_number": get_output_vat_account(invoice["vat_treatment"]),
          "debit_amount": Decimal(0),
          "credit_amount": _d(vat_sek),
          "line_description": f"Utgående moms faktura {tag}",
          "dimensions": default_dimensions,
        }
      )
    else:
      lines.extend(_sales_vat_lines(invoice["vat_treatment"], _num(invoice["subtotal"]), default_dimensions))
  return lines


def build_invoice_registration_lines(invoice: Mapping[str, Any], entity_type: str, number_override: str | None = None) -> list[dict[str, Any]]:
  """buildInvoiceRegistrationLines: the faktureringsmetoden registration verifikat of an issued invoice.

  Dr 1510 [total incl VAT, minus ROT/RUT] / Dr 1513 [ROT/RUT per item] / Cr 30xx [per rate and account] /
  Cr 26xx [per rate]; periodiserade lines credit the 29xx interim account. `number_override` replaces the invoice
  number in the line texts (self-billing received)."""
  lines: list[dict[str, Any]] = []
  is_foreign = invoice.get("currency") != "SEK"
  tag = number_override if number_override is not None else invoice_tag(invoice)
  default_dimensions = dimensions.coerce_dimensions_bag(invoice.get("default_dimensions"))
  items = invoice.get("items") or []

  credit_lines: list[dict[str, Any]] = []
  if items:
    credit_lines.extend(
      generate_per_rate_lines(
        items,
        invoice["vat_treatment"],
        entity_type,
        tag,
        invoice.get("currency"),
        invoice.get("exchange_rate"),
        defer_accruals=True,
        default_dimensions=default_dimensions,
        goods_delivery_country=invoice.get("delivery_country"),
      )
    )
  else:
    credit_lines.extend(_header_fallback_lines(invoice, entity_type, tag, default_dimensions, registration=True))

  rot_lines, rot_total = generate_rot_rut_lines(items, tag, invoice.get("currency"), invoice.get("exchange_rate"), default_dimensions) if items else ([], 0.0)

  total_credits = _net_credits(credit_lines)
  debit_amount = (
    _r2(total_credits)
    if is_foreign
    else _num(header_to_sek_or_throw(invoice["total"], invoice.get("total_sek"), invoice.get("currency"), invoice.get("exchange_rate")))
  )
  ar_amount = _r2(debit_amount - rot_total)

  lines.append(
    {
      "account_number": "1510",
      "debit_amount": from_double(ar_amount),
      "credit_amount": Decimal(0),
      "line_description": f"Faktura {tag}",
      "dimensions": default_dimensions,
      **currency.build_currency_metadata(invoice.get("currency"), invoice["total"] if is_foreign else None, invoice.get("exchange_rate")),
    }
  )
  lines.extend(rot_lines)
  lines.extend(credit_lines)
  return lines


def build_credit_note_lines(credit_note: Mapping[str, Any], entity_type: str, original_voucher_ref: str | None = None) -> list[dict[str, Any]]:
  """buildCreditNoteLines: the credit-note verifikat, the original's lines reversed (Dr 30xx / Dr 26xx /
  Cr 1510 minus ROT/RUT / Cr 1513). `original_voucher_ref` ("A-42") goes into the line texts (BFL 5 kap. 5 §)."""
  lines: list[dict[str, Any]] = []
  tag = invoice_tag(credit_note)
  line_suffix = f" (avser {original_voucher_ref})" if original_voucher_ref else ""
  default_dimensions = dimensions.coerce_dimensions_bag(credit_note.get("default_dimensions"))
  items = credit_note.get("items") or []
  cur, rate = credit_note.get("currency"), credit_note.get("exchange_rate")

  debit_lines: list[dict[str, Any]] = []
  if items:
    credit_lines = generate_per_rate_lines(
      items,
      credit_note["vat_treatment"],
      entity_type,
      tag,
      cur,
      rate,
      defer_accruals=True,
      default_dimensions=default_dimensions,
      goods_delivery_country=credit_note.get("delivery_country"),
    )
    # Callers hand in items negated with -Math.abs, so every generated line already sits on the debit side; |net|
    # as the debit reproduces the pre-creditNatural output.
    for line in credit_lines:
      debit_lines.append(
        {
          **line,
          "debit_amount": from_double(_r2(abs(_num(line.get("credit_amount")) - _num(line.get("debit_amount"))))),
          "credit_amount": Decimal(0),
          "line_description": f"Kreditfaktura {tag}{line_suffix}",
        }
      )
  else:
    abs_subtotal = abs(_num(header_to_sek_or_throw(credit_note["subtotal"], credit_note.get("subtotal_sek"), cur, rate)))
    abs_vat = abs(_num(header_to_sek_or_throw(credit_note["vat_amount"], credit_note.get("vat_amount_sek"), cur, rate)))
    debit_lines.append(
      {
        "account_number": get_revenue_account(credit_note["vat_treatment"], entity_type, credit_note.get("delivery_country")),
        "debit_amount": from_double(abs_subtotal),
        "credit_amount": Decimal(0),
        "line_description": f"Kreditfaktura {tag}",
        "dimensions": default_dimensions,
      }
    )
    if abs_vat > 0:
      debit_lines.append(
        {
          "account_number": get_output_vat_account(credit_note["vat_treatment"]),
          "debit_amount": from_double(abs_vat),
          "credit_amount": Decimal(0),
          "line_description": f"Moms kreditfaktura {tag}{line_suffix}",
          "dimensions": default_dimensions,
        }
      )

  lines.extend(debit_lines)
  rot_lines, rot_total = generate_rot_rut_lines(items, tag, cur, rate, default_dimensions, "credit") if items else ([], 0.0)

  total_debits = 0.0
  for line in debit_lines:
    total_debits = total_debits + _num(line.get("debit_amount"))
  lines.append(
    {
      "account_number": "1510",
      "debit_amount": Decimal(0),
      "credit_amount": from_double(round_ore_double(total_debits - rot_total)),
      "line_description": f"Kreditfaktura {tag}",
      "dimensions": default_dimensions,
    }
  )
  lines.extend(rot_lines)
  return lines


def invoice_cash_bank_sek(bank_transaction: Mapping[str, Any] | None = None) -> Decimal | None:
  """invoiceCashBankSek: the SEK that arrived on a matched SEK bank row (öre-rounded magnitude), else None (a foreign
  row settles with a kursdiff, never öresavrundning)."""
  if not bank_transaction or bank_transaction.get("currency") != "SEK":
    return None
  return from_double(round_ore_double(abs(_num(bank_transaction.get("amount")))))


def _line_deduction_amounts(items: Sequence[Mapping[str, Any]], currency_: str | None, side: Literal["debit", "credit"]) -> list[float]:
  """lineDeductionAmounts: each item's skattereduktion as the invoice stores it (invoice_items.deduction_amount), 0 for an
  item without one. Rows never saved carry none and get compute_deduction's (computeLineDeductions from bookkeeping.delta.21)."""
  if all(not item.get("deduction_type") or item.get("deduction_amount") is not None for item in items):
    return [_num(item.get("deduction_amount")) for item in items]
  sign = abs if side == "credit" else float
  return [
    to_double(
      invoicing.compute_deduction(
        {
          "unit_price": sign(_num(item.get("unit_price"))),
          "quantity": sign(_num(item.get("quantity"))),
          "discount_percent": item.get("discount_percent") if item.get("discount_percent") is not None else 0,
          "deduction_type": item["deduction_type"],
          "work_type": item.get("work_type"),
          "vat_rate": item.get("vat_rate"),
        }
      )
    )
    if item.get("deduction_type")
    else 0.0
    for item in items
  ]


def _item_gross(item: Mapping[str, Any]) -> float:
  return _num(item.get("line_total")) + _num(item.get("vat_amount"))


def _item_sign(item: Mapping[str, Any]) -> int:
  """The sign of an item's price: a kreditfaktura's rows are negative."""
  return -1 if _item_gross(item) < 0 else 1


def _deduction_share_item(item: Mapping[str, Any], amount: float, sign: int) -> dict[str, Any]:
  """The item holding only `amount` (a magnitude) of a deduction line's price."""
  vat, revenue = split_gross_vat(amount, to_double(item["vat_rate"]) / 100)
  return {
    **item,
    "quantity": sign,
    "unit_price": from_double(revenue),
    "discount_percent": 0,
    "line_total": from_double(sign * revenue),
    "vat_amount": from_double(sign * vat),
    "deduction_amount": from_double(amount),
  }


def split_deduction_share(items: Sequence[Mapping[str, Any]] | None, currency_: str | None) -> dict[str, Any] | None:
  """splitDeductionShare: Skatteverket's share of a ROT/RUT or grön teknik invoice, taken off the invoice's own lines
  for bokslutsmetodens two steps: {customerItems, deductionItems, deductionSek}.

  Bokslutsmetoden reports moms when payment is received (ML 2023:200 7 kap. 16 §), and the skattereduktion is the part
  of the price Skatteverket pays, so it is received only when the payout arrives: moms on what the customer paid when
  the customer pays, and "momsen på rotavdraget" when the payout has arrived (Skatteverket, "Så fungerar rotavdraget",
  Momsmetoder). The försäljning behind that moms (ruta 05) waits with it.

  Each deduction line's share is its deduction split at the line's own momssats. customerItems are the items with that
  share taken out, deductionItems one item per deduction line holding only the share; the per-rate builder books both
  exactly as it books the whole invoice, so per account the two add up, to the öre, to the faktureringsmetod
  registration. A kreditfaktura's rows carry the credit's sign, and so do both halves.

  None when the invoice books in one step: no deduction, a foreign currency, or a deduction line without its own
  momssats or with a deduction above the line's price."""
  if not items or not is_ledger_currency(currency_):
    return None
  net = 0.0
  for item in items:
    net = net + _num(item.get("line_total")) + _num(item.get("vat_amount"))
  amounts = _line_deduction_amounts(items, currency_, "credit" if net < 0 else "debit")

  customer_items: list[dict[str, Any]] = []
  deduction_items: list[dict[str, Any]] = []
  deduction_sek = 0.0
  for item, stored in zip(items, amounts, strict=True):
    amount = round_ore_double(abs(stored)) if item.get("deduction_type") else 0.0
    if not amount > 0:
      customer_items.append(dict(item))
      continue
    vat_rate = item.get("vat_rate")
    if item.get("line_type") == "text" or not isinstance(vat_rate, int | float | Decimal) or not math.isfinite(vat_rate):
      return None
    if amount > round_ore_double(abs(_item_gross(item))):
      return None
    share = _deduction_share_item(item, amount, _item_sign(item))
    deduction_items.append(share)
    customer_items.append(
      {
        **item,
        "line_total": from_double(round_ore_double(_num(item.get("line_total")) - _num(share["line_total"]))),
        "vat_amount": from_double(round_ore_double(_num(item.get("vat_amount")) - _num(share["vat_amount"]))),
        "deduction_type": None,
        "deduction_amount": 0,
      }
    )
    deduction_sek = round_ore_double(deduction_sek + amount)
  if not deduction_items:
    return None
  return {"customerItems": customer_items, "deductionItems": deduction_items, "deductionSek": from_double(deduction_sek)}


def _is_output_vat_line(line: Mapping[str, Any]) -> bool:
  """Output VAT accounts (26xx) never absorb the rounding residual."""
  return str(line["account_number"]).startswith("26")


def installment_output_vat(lines: Sequence[Mapping[str, Any]]) -> Decimal:
  """installmentOutputVat: the utgående moms an installment's lines book, the net credit on its moms lines."""
  return from_double(round_ore_double(_net_credits([line for line in lines if _is_output_vat_line(line)])))


def _header_rounding_ore(invoice: Mapping[str, Any], credit_lines: Sequence[Mapping[str, Any]], total_credits: float, debit_side: float) -> float:
  """The invoice's own öresavrundning: a SEK header whose total is the rounded amount to pay while its rows carry the
  öre (an invoice imported with Att betala as its total). The debit side books what is owed and the credit side the
  rows, so the gap goes on 3740. Only when the debit side is the rows' total rounded to whole kronor by the
  öresavrundning rule and the header's moms is the moms the rows book; any other gap is left and the engine refuses the
  unbalanced entry."""
  rows_total = round_ore_double(total_credits)
  if rows_total == debit_side:
    return 0.0
  displayed = invoicing.get_display_total({"total": rows_total, "currency": "SEK", "ore_rounding": True}, None)["displayed"]
  if to_double(displayed) != debit_side:
    return 0.0
  if invoice.get("vat_amount") is None:
    return 0.0
  header_vat = header_to_sek_or_throw(invoice["vat_amount"], invoice.get("vat_amount_sek"), invoice.get("currency"), invoice.get("exchange_rate"))
  return round_ore_double(rows_total - debit_side) if equal_ore(installment_output_vat(credit_lines), header_vat) else 0.0


def build_invoice_cash_lines(
  invoice: Mapping[str, Any],
  entity_type: str,
  customer_name: str | None = None,
  settlement_account_number: str = "1930",
  known_bank_sek: Any = None,
  overpayment_account: str | None = None,
  options: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """buildInvoiceCashLines: the kontantmetoden verifikat of a received payment ({description, lines}).

    Debit  1930 Företagskonto       [customer share, or the bank amount]
    Debit  1513 Skatteverket        [ROT/RUT deduction]  (one step only)
    Credit 30xx Försäljning         [subtotal per rate]
    Credit 26xx Utgående moms       [vat per rate]
    Dr/Cr  3740 Öresavrundning      [bank vs share gap, plus a header total rounded off its rows]
    Dr/Cr  7960/3960 Kursdiff       [foreign invoice: bank vs share]
    Credit 2420/3740 Överbetalning  [bank above share]
    Debit  6570 Avgift betaltjänst  [bank below share]

  `known_bank_sek`: the SEK that arrived (invoice_cash_bank_sek). On a SEK invoice a gap under one krona to the
  customer share is öresavrundning; revenue and moms stay on the invoice amounts. On a foreign invoice revenue and moms
  stay at the invoice's rate, 1930 takes what arrived and the gap is the realised kursvinst or kursförlust (crm#1551).

  `overpayment_account` takes a krona or more ABOVE the customer share when it may (overpayment.py);
  options.feeAccount a krona or more BELOW it as the payment provider's fee (payment_fee.py, crm#1364), measured
  against the customer share only.

  options.deferDeductionShare (kontantmetoden, i.e. bokslutsmetoden, only): a ROT/RUT or grön teknik invoice books its
  first step only, the försäljning and moms of what the customer pays, with no 1513 leg; Skatteverket's share is
  booked when its payout arrives (build_deduction_recognition_lines) or by the year-end carry. Off, the deduction is a
  1513 fordran booked here with the full revenue and moms: right for a kontantfaktura under faktureringsmetoden."""
  opts = options or {}
  is_foreign = invoice.get("currency") != "SEK"
  tag = invoice_tag(invoice)
  default_dimensions = dimensions.coerce_dimensions_bag(invoice.get("default_dimensions"))
  items = invoice.get("items") or []
  description = build_invoice_description("Kontantbetalning kundfaktura", invoice.get("invoice_number"), customer_name, str(invoice["id"]))

  split = split_deduction_share(items, invoice.get("currency")) if opts.get("deferDeductionShare") else None
  if items:
    credit_lines = generate_per_rate_lines(
      split["customerItems"] if split else items,
      invoice["vat_treatment"],
      entity_type,
      tag,
      invoice.get("currency"),
      invoice.get("exchange_rate"),
      default_dimensions=default_dimensions,
      goods_delivery_country=invoice.get("delivery_country"),
    )
  else:
    credit_lines = _header_fallback_lines(invoice, entity_type, tag, default_dimensions, registration=False)

  rot_lines: list[dict[str, Any]] = []
  rot_total = 0.0
  if split:
    rot_total = _num(split["deductionSek"])
  elif items:
    rot_lines, rot_total = generate_rot_rut_lines(items, tag, invoice.get("currency"), invoice.get("exchange_rate"), default_dimensions)

  total_credits = _net_credits(credit_lines)
  cash_debit = (
    _r2(total_credits)
    if is_foreign
    else _num(header_to_sek_or_throw(invoice["total"], invoice.get("total_sek"), invoice.get("currency"), invoice.get("exchange_rate")))
  )
  customer_share = round_ore_double(cash_debit - rot_total)
  bank_sek = _num(known_bank_sek)
  ore_gap = overpayment = fee = Decimal(0)
  fx_gain = 0.0
  fee_account = opts.get("feeAccount")
  if customer_share > 0 and bank_sek > 0:
    if is_foreign:
      # The customer share is the invoice's foreign amount at its own rate, so the whole gap is kursdiff. > 0 is a gain.
      fx_gain = round_ore_double(bank_sek - customer_share)
    else:
      ore_gap = ore_settlement_residual(customer_share, bank_sek)
      excess = overpayment_excess(customer_share, bank_sek)
      if excess != 0 and overpayment_account and overpayment_allowed(overpayment_account, excess):
        overpayment = excess
      shortfall = payment_fee_shortfall(customer_share, bank_sek)
      if shortfall != 0 and fee_account and payment_fee_allowed(fee_account, shortfall, customer_share):
        fee = shortfall
  bank_amount = round_ore_double(customer_share - to_double(ore_gap) + to_double(overpayment) - to_double(fee) + fx_gain)
  rot_debits = to_double(sum_ore(_num(line["debit_amount"]) - _num(line["credit_amount"]) for line in rot_lines))
  invoice_ore = 0.0 if is_foreign else _header_rounding_ore(invoice, credit_lines, total_credits, round_ore_double(customer_share + rot_debits))

  lines: list[dict[str, Any]] = [
    {
      "account_number": settlement_account_number,
      "debit_amount": from_double(bank_amount),
      "credit_amount": Decimal(0),
      "line_description": description,
      "dimensions": default_dimensions,
    },
    *rot_lines,
    *credit_lines,
  ]
  if invoice_ore != 0:
    lines.append({**ore_rounding_line(invoice_ore, "customer"), "dimensions": default_dimensions})
  if ore_gap != 0:
    lines.append({**ore_rounding_line(ore_gap, "customer"), "dimensions": default_dimensions})
  if overpayment != 0 and overpayment_account:
    lines.append({**overpayment_line(overpayment, overpayment_account), "dimensions": default_dimensions})
  if fee != 0 and fee_account:
    lines.append({**payment_fee_line(fee, fee_account), "dimensions": default_dimensions})
  if fx_gain != 0:
    lines.append({**fx_difference_line(fx_gain), "dimensions": default_dimensions})

  return {"description": description, "lines": lines}
