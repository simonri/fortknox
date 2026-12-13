"""Which way an underlag's money went against a bank row (src/lib/documents/underlag-bank-candidates.ts).

Rank unbooked bank rows as the payment of one underlag (an inbox item's extracted document): the one ranking behind both
inbox surfaces that offer a bank row for an underlag, the match picker and Bokför direkt, and the candidates an agent is
handed. The score is core_receipt_matcher's: amount, date and the supplier's name against the row's merchant/description.
Amounts compare currency-aware: same currency raw, otherwise through SEK (the row's stored SEK value, the underlag's via
the Riksbank rate the caller fetched). A foreign underlag with no rate yet has no amount signal rather than a wrong one
(750 EUR is not 750 SEK). A document with no total (bankintyg, avtal) scores against its closest prominent amount,
discounted, so a printed figure never presents as the certainty a real total gives.

bankAmountGoesTheWay, directionWhenNamed, underlagPaymentDirection and underlagPaymentFacts were ported early by
documents.api.04 (bank-match decide, fit and refresh import them); underlagTotalSek and the ranking by documents.api.06.
The browser keeps its own copy (apps/web/src/lib/documents/underlag-bank-candidates.ts).
"""

import math
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.bookkeeping.book_direct_prefill import book_direct_document_currency
from api.common.pdf.number_text import js_date_parse_ms
from api.common.zod import js_trim
from api.currency.currency_utils import resolve_sek_amount, sek_of_foreign
from api.documents.core_receipt_matcher import (
  FALLBACK_CONFIDENCE_FACTOR,
  amount_variance_for_match,
  best_prominent_amount_variance,
  calculate_match_confidence,
  calculate_merchant_similarity,
)
from api.money import Number, round_ore, round_ore_double, to_double

# Date tolerance used only for RANKING (nothing is filtered by date). Far wider than the receipt matcher's tight +-3
# days, so a payment landing weeks or months after the invoice still earns partial date credit and the true match
# floats to the top, instead of every candidate collapsing to "Svag match".
UNDERLAG_MATCH_DATE_TOLERANCE_DAYS = 120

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


def underlag_total_sek(facts: UnderlagPaymentFacts, fx_rate: Number | None) -> Number | None:
  """The underlag total in kronor: itself on SEK, through the fetched rate otherwise, else None."""
  if facts["total"] is None:
    return None
  if facts["currency"] == "SEK":
    return facts["total"]
  if fx_rate is not None:
    return sek_of_foreign(facts["total"], fx_rate)
  return None


class RankedBankRow(TypedDict):
  """One ranked candidate (the TS camelCase keys snake_cased)."""

  row: Mapping[str, Any]
  # The row's currency, upper-case, SEK when absent.
  currency: str
  # SEK equivalent of a foreign row, for the "ca ... kr" hint; None on SEK rows.
  amount_sek: Decimal | None
  confidence: float
  reasons: list[str]


def _time_ms(value: Any) -> float:
  """`new Date(value).getTime()` for a date string or epoch milliseconds; NaN for an Invalid Date."""
  if isinstance(value, str):
    ms = js_date_parse_ms(value)
    return math.nan if ms is None else float(ms)
  return to_double(value) if _is_number(value) else math.nan


def rank_bank_rows_for_underlag(
  rows: Sequence[Mapping[str, Any]],
  facts: UnderlagPaymentFacts,
  fx_rate: Number | None,
  today: datetime | None = None,
) -> list[RankedBankRow]:
  """Best match first. `today` (now when left out) anchors the date score when the underlag has no date. A row going
  the other way (money in for a purchase, money out for a credit note) is not a candidate at all. Rows are unbooked
  bank rows as /api/transactions?unmatched=true answers them (id, date, description, merchant_name, amount, currency,
  amount_sek, exchange_rate)."""
  total_sek = underlag_total_sek(facts, fx_rate)
  if facts["invoice_date"]:
    anchor_ms = _time_ms(facts["invoice_date"])
  else:
    anchor_ms = (today or datetime.now().astimezone()).timestamp() * 1000
  ranked: list[RankedBankRow] = []
  for row in rows:
    if not bank_amount_goes_the_way(row["amount"], facts["direction"]):
      continue
    currency = (row.get("currency") or "SEK").upper()
    row_sek = (
      row["amount"]
      if currency == "SEK"
      else resolve_sek_amount(row["amount"], row.get("amount_sek"), row.get("currency"), row.get("exchange_rate"))
    )

    # None when uncomparable: the matcher then drops the amount signal.
    amount_variance = amount_variance_for_match(facts["total"], facts["currency"], total_sek, row["amount"], currency, row_sek)
    fallback = (
      best_prominent_amount_variance(facts["prominent_amounts"], facts["currency"], row["amount"], currency, row_sek)
      if facts["total"] is None and len(facts["prominent_amounts"]) > 0
      else None
    )
    if fallback:
      amount_variance = fallback.variance

    date_variance = abs((_time_ms(row["date"]) - anchor_ms) / (1000 * 60 * 60 * 24))
    merchant = row.get("merchant_name") or row.get("description") or ""
    similarity = calculate_merchant_similarity(facts["supplier"], merchant) if facts["supplier"] else 0.0
    scored = calculate_match_confidence(date_variance, amount_variance, similarity, UNDERLAG_MATCH_DATE_TOLERANCE_DAYS)
    ranked.append(
      {
        "row": row,
        "currency": currency,
        "amount_sek": None if currency == "SEK" else round_ore(row_sek),
        "confidence": round_ore_double(scored.confidence * FALLBACK_CONFIDENCE_FACTOR) if fallback else scored.confidence,
        "reasons": scored.match_reasons,
      }
    )
  return sorted(ranked, key=lambda r: r["confidence"], reverse=True)
