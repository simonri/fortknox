"""Which way an underlag's money went against a bank row (src/lib/documents/underlag-bank-candidates.ts).

bankAmountGoesTheWay and directionWhenNamed ported early by documents.api.04 (bank-match/decide.ts and fit.ts import
them), and underlagPaymentDirection and underlagPaymentFacts by the same chunk (bank-match/refresh.ts mayBePaidBy); the
rest of the file (underlagTotalSek and the candidate ranking) is documents.api.06's.
"""

import math
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.bookkeeping.book_direct_prefill import book_direct_document_currency
from api.common.pdf.number_text import js_date_parse_ms
from api.common.zod import js_trim
from api.money import Number, to_double

type UnderlagDirection = Literal["out", "in"] | None


def bank_amount_goes_the_way(amount: Number, direction: UnderlagDirection) -> bool:
  """Whether a bank amount moved the way the underlag's money went: out is a row below zero, in a row above it; a
  None direction takes either. The one comparison every door that pairs an underlag with a bank row makes, so a
  purchase receipt is never offered for a refund that came in, nor a refund for the purchase it refunds (crm#1779)."""
  if direction is None:
    return True
  return to_double(amount) < 0 if direction == "out" else to_double(amount) > 0


def direction_when_named(direction: UnderlagDirection, seller: str | None) -> UnderlagDirection:
  """The direction a door may hold a document to when it judges a pairing it did not rank itself (the fit gate on a
  chosen pairing, the candidates an agent is handed for one transaction): the document's own, but only when it names
  its seller; None, either way, otherwise. The reading leaves the company itself out as seller (extract-invoice-fields
  stripOwnCompanyAsSupplier) and the inbox has no kind for a sales invoice, so a nameless "supplier invoice" is as
  often the company's own invoice, paid by money coming in: of the 83 agent attaches of an invoice or a receipt to
  money in over the 30 days to 2026-11-11, 69 named no seller."""
  return direction if isinstance(seller, str) and js_trim(seller) != "" else None


class UnderlagPaymentFacts(TypedDict):
  """What an underlag says about the payment it expects (the TS camelCase keys snake_cased)."""

  # The document total, or None when there is none or it is only a promoted prominent amount.
  total: Any
  # The document currency, upper-case, SEK when absent.
  currency: str
  # The extracted invoice date when it parses.
  invoice_date: Any
  supplier: Any
  # Printed amounts, used only when there is no total.
  prominent_amounts: list[dict[str, Any]]
  # Out for a purchase (an invoice, a receipt), in for a credit note or a refund (a total below zero). None when the
  # document says neither; then a row of either sign may be its payment.
  direction: UnderlagDirection


def _dig(value: Any, *keys: str) -> Any:
  for key in keys:
    if not isinstance(value, dict):
      return None
    value = value.get(key)
  return value


def _is_number(value: Any) -> bool:
  return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def underlag_payment_direction(extracted: Any) -> UnderlagDirection:
  """Which way an underlag's money went, read off its extraction: out for a purchase (a supplier invoice, a receipt),
  in for a credit note or a refund (a total below zero). None for any other document, which says neither."""
  kind = _dig(extracted, "documentKind")
  if kind == "credit_note":
    return "in"
  if kind not in ("supplier_invoice", "receipt"):
    return None
  total = _dig(extracted, "totals", "total")
  return "in" if _is_number(total) and to_double(total) < 0 else "out"


def _parses_as_date(raw: Any) -> bool:
  """`!Number.isNaN(new Date(raw).getTime())` for the values a reading carries."""
  if isinstance(raw, str):
    return js_date_parse_ms(raw) is not None
  return _is_number(raw) and math.isfinite(to_double(raw)) and abs(to_double(raw)) <= 8.64e15


def _is_printed_amount(entry: Any) -> bool:
  amount = _dig(entry, "amount")
  return _is_number(amount) and math.isfinite(to_double(amount)) and to_double(amount) != 0


def underlag_payment_facts(extracted: Any) -> UnderlagPaymentFacts:
  """What an underlag says about its payment. A total promoted from the document's single prominent amount
  (totalSource 'prominent') is fallback-grade evidence, not an invoice total: it scores through the discounted
  fallback path. A user-edited total has the stamp cleared and counts at full weight."""
  total = None if _dig(extracted, "totalSource") == "prominent" else _dig(extracted, "totals", "total")
  raw_date = _dig(extracted, "invoice", "invoiceDate")
  invoice_date = raw_date if raw_date and _parses_as_date(raw_date) else None
  prominent = _dig(extracted, "prominentAmounts") or []
  return {
    "total": total,
    "currency": book_direct_document_currency(extracted),
    "invoice_date": invoice_date,
    "supplier": _dig(extracted, "supplier", "name"),
    "prominent_amounts": [a for a in prominent if _is_printed_amount(a)] if total is None else [],
    "direction": underlag_payment_direction(extracted),
  }
