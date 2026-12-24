"""src/lib/invoices/supplier-invoice-matching.ts: auto-match expense transactions to unpaid supplier invoices.

4-pass matching (ordered by confidence):
  1. payment reference/OCR exact match -> 0.98
  2. exact amount + bankgiro/plusgiro (in the description, or the counterparty giro) -> 0.92
  3. exact amount + payment date within [invoice_date - 5, due_date + 5] -> 0.85
  4. fuzzy amount (within 5) + a supplier name word in the description -> 0.70

A Pass-3 winner is flagged `ambiguous` when more than one invoice matched the same amount in-window: callers demote
it to a suggestion. Amounts are only compared inside one unit (passes 2-4): same currency -> raw magnitudes,
different currencies -> both sides in SEK from stored values, and no stored conversion -> the invoice is not offered.
Pass 1 needs no amount.

Rows are the PostgREST JSON shape (strings for dates, numbers for amounts) or SQLAlchemy rows with Decimal and date
values; amounts are compared as the doubles the TS held.
"""

import math
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any, Literal, NotRequired, TypedDict

from api.common.dates import days_between_iso
from api.common.invariants.reference_number import description_mentions_reference, normalize_ocr_reference
from api.common.js_regex import js_re
from api.currency.currency_utils import resolve_sek_amount_or_null
from api.invoices.matchable_statuses import is_matchable_supplier_invoice_status
from api.money import js_math_round, to_double
from api.transactions.giro_counterparty import counterparty_giro_digits, giro_key

_DAY_MS = 24 * 60 * 60 * 1000

_NAME_STRIP = js_re(r"[^\w\såäöé]")
_WHITESPACE = js_re(r"\s+")

type SupplierInvoiceMatchMethod = Literal["payment_reference", "amount_bankgiro", "amount_date", "fuzzy_name"]


class SupplierInvoiceMatch(TypedDict):
  supplierInvoice: Mapping[str, Any]
  confidence: float
  matchMethod: SupplierInvoiceMatchMethod
  # True only for a Pass-3 match that more than one invoice shared in-window; absent otherwise.
  ambiguous: NotRequired[bool]


def _normalize_currency(code: str | None) -> str:
  """A missing code means SEK (transactions.currency is nullable); codes compare case-insensitively."""
  return (code or "SEK").upper()


def _num(value: Any) -> float:
  """The JS number of a row field: null reads as 0 in arithmetic."""
  return 0.0 if value is None else to_double(value)


def _r2(x: float) -> float:
  return js_math_round(x * 100) / 100


def _remaining_total_sek(invoice: Mapping[str, Any], remaining: float) -> float | None:
  """The stored SEK total pro-rated to the unpaid part, or None when there is nothing to pro-rate."""
  total = _num(invoice.get("total"))
  if invoice.get("total_sek") is None or not total:
    return None
  return _r2((remaining / total) * to_double(invoice["total_sek"]))


def _comparable_amounts(transaction: Mapping[str, Any], invoice: Mapping[str, Any], remaining: float) -> tuple[float, float] | None:
  """(transaction value, invoice value) as positive magnitudes in one shared unit, or None."""
  tx_currency = _normalize_currency(transaction.get("currency"))
  invoice_currency = _normalize_currency(invoice.get("currency"))
  tx_amount = _num(transaction.get("amount"))

  if tx_currency == invoice_currency:
    return abs(tx_amount), abs(remaining)

  # Only from stored conversions: a missing rate must mean "not comparable", never "assume SEK".
  tx_sek = resolve_sek_amount_or_null(tx_amount, transaction.get("amount_sek"), tx_currency, transaction.get("exchange_rate"))
  if tx_sek is None:
    return None
  invoice_sek = resolve_sek_amount_or_null(remaining, _remaining_total_sek(invoice, remaining), invoice_currency, invoice.get("exchange_rate"))
  if invoice_sek is None:
    return None
  return abs(to_double(tx_sek)), abs(to_double(invoice_sek))


def _date_ms(value: Any) -> float | None:
  """`new Date(value).getTime()` for a DATE column (the TS runs in UTC); None where JS gives NaN."""
  if isinstance(value, datetime):
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp() * 1000
  if isinstance(value, date):
    return float((value - date(1970, 1, 1)).days * _DAY_MS)
  if not isinstance(value, str):
    return None
  days = days_between_iso("1970-01-01", value)
  if not math.isnan(days):
    return float(days * _DAY_MS)
  try:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
  except ValueError:
    return None
  return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp() * 1000


def _supplier_field(invoice: Mapping[str, Any], key: str) -> Any:
  supplier = invoice.get("supplier")
  return supplier.get(key) if isinstance(supplier, Mapping) else None


def find_supplier_invoice_match(transaction: Mapping[str, Any], unpaid_invoices: list[Mapping[str, Any]]) -> SupplierInvoiceMatch | None:
  """findSupplierInvoiceMatch: the best supplier invoice for an expense transaction, or None. Expects the `supplier`
  relation on each invoice (name, bankgiro, plusgiro); only invoices in a status that takes a payment, with a remainder, qualify."""
  if not unpaid_invoices:
    return None

  if abs(_num(transaction.get("amount"))) == 0:
    return None

  best_match: SupplierInvoiceMatch | None = None
  # More than one in-window exact-amount invoice makes a Pass-3 winner ambiguous.
  amount_date_match_count = 0
  tx_giros = counterparty_giro_digits(transaction)

  for invoice in unpaid_invoices:
    if not is_matchable_supplier_invoice_status(invoice.get("status")):
      continue
    remaining = _num(invoice["remaining_amount"] if invoice.get("remaining_amount") is not None else invoice.get("total"))
    if remaining <= 0:
      continue

    # Pass 1: payment reference/OCR exact match.
    tx_reference = transaction.get("reference")
    invoice_reference = invoice.get("payment_reference")
    if tx_reference and invoice_reference:
      tx_ref = normalize_ocr_reference(tx_reference)
      inv_ref = normalize_ocr_reference(invoice_reference)
      if tx_ref and inv_ref and tx_ref == inv_ref:
        return {"supplierInvoice": invoice, "confidence": 0.98, "matchMethod": "payment_reference"}

    # Passes 2-4 compare amounts: no common unit -> not a candidate at all.
    comparison = _comparable_amounts(transaction, invoice, remaining)
    if comparison is None:
      continue
    tx_value, invoice_value = comparison

    # Pass 2: exact amount + bankgiro/plusgiro.
    amount_match = abs(tx_value - invoice_value) < 0.005
    if amount_match:
      description = transaction.get("description")
      supplier_bg = _supplier_field(invoice, "bankgiro")
      supplier_pg = _supplier_field(invoice, "plusgiro")
      bg_match = description_mentions_reference(description, normalize_ocr_reference(supplier_bg))
      pg_match = description_mentions_reference(description, normalize_ocr_reference(supplier_pg))
      # The row's counterparty giro as the shared reading sees it (the bank's counterparty account, or a formatted or padded
      # BG/PG number the digits above miss) against the card's and the invoice's stated giro. Never Bankgirot's own-giro
      # settlement.
      giros = (giro_key(giro) for giro in (supplier_bg, supplier_pg, invoice.get("payee_bankgiro"), invoice.get("payee_plusgiro")))
      if bg_match or pg_match or any(giro and giro in tx_giros for giro in giros):
        return {"supplierInvoice": invoice, "confidence": 0.92, "matchMethod": "amount_bankgiro"}

    # Pass 3: exact amount + payment date within the credit period, [invoice_date - 5, due_date + 5]; with one date
    # known, ~30 days on the missing side.
    invoice_date = invoice.get("invoice_date")
    due_date = invoice.get("due_date")
    if amount_match and (invoice_date or due_date):
      tx_ms = _date_ms(transaction.get("date"))
      invoice_ms = _date_ms(invoice_date) if invoice_date else None
      due_ms = _date_ms(due_date) if due_date else None
      # A date that does not parse is NaN in the TS: every comparison with it is false.
      start_ms = (invoice_ms - 5 * _DAY_MS if invoice_ms is not None else None) if invoice_date else (due_ms - 35 * _DAY_MS if due_ms is not None else None)
      end_ms = (due_ms + 5 * _DAY_MS if due_ms is not None else None) if due_date else (invoice_ms + 35 * _DAY_MS if invoice_ms is not None else None)

      if tx_ms is not None and start_ms is not None and end_ms is not None and start_ms <= tx_ms <= end_ms:
        amount_date_match_count += 1
        if best_match is None or 0.85 > best_match["confidence"]:
          best_match = {"supplierInvoice": invoice, "confidence": 0.85, "matchMethod": "amount_date"}

    # Pass 4: fuzzy amount (within 5, in the unit _comparable_amounts settled on) + a supplier name word (3+ chars)
    # in the description.
    fuzzy_amount_match = abs(tx_value - invoice_value) <= 5.00
    supplier_name = _supplier_field(invoice, "name")
    if fuzzy_amount_match and supplier_name:
      tx_desc = (transaction.get("description") or "").lower()
      name_words = [w for w in _WHITESPACE.split(_NAME_STRIP.sub("", supplier_name.lower())) if len(w) >= 3]
      if any(word in tx_desc for word in name_words):
        if best_match is None or 0.70 > best_match["confidence"]:
          best_match = {"supplierInvoice": invoice, "confidence": 0.70, "matchMethod": "fuzzy_name"}

  if best_match is not None and best_match["matchMethod"] == "amount_date" and amount_date_match_count > 1:
    best_match["ambiguous"] = True

  return best_match
