"""Probable underlag for a bank row among the inbox items nobody has matched yet (port of
src/lib/agent-context/underlag-candidates.ts).

WhatsApp intake never writes invoice_inbox_items.matched_transaction_id, so a receipt sent there is invisible to every lookup that
goes through it, and the assistant reports a missing underlag we are holding. A candidate is a PROPOSAL, never a link: nothing here
writes one, and a person confirms it. The scoring is pure; only find_underlag_candidates reads.

The scores and the amounts they compare are doubles, as in the receipt matcher (api.documents.core_receipt_matcher).
"""

import math
from collections.abc import Mapping, Sequence
from functools import cmp_to_key
from typing import Any, Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.format import intl_decimal
from api.common.pdf.number_text import js_date_parse_ms
from api.common.zod import js_trim
from api.currency.currency_utils import resolve_sek_amount
from api.documents import core_receipt_matcher as matcher
from api.documents.inbox_item_state import WHERE_INBOX_ITEM_OPEN
from api.documents.underlag_bank_candidates import bank_amount_goes_the_way, direction_when_named, underlag_payment_direction
from api.money import round_ore_double, to_double
from api.reconciliation import db

CANDIDATE_MIN_CONFIDENCE: Final = 0.6
"""Stricter than the receipt picker, where a person judges a ranked list: a candidate named here is reasoned from by an agent, and a
wrong receipt on the wrong row is a mis-booking."""

CANDIDATE_LIMIT: Final = 3

# Only the strongest few are used, so reading deeper into an old backlog cannot change the answer for a recent row.
_CANDIDATE_SCAN_LIMIT: Final = 50

_DAY_MS: Final = 1000 * 60 * 60 * 24


def _is_printed_amount(entry: Any) -> bool:
  amount = entry.get("amount") if isinstance(entry, Mapping) else None
  return isinstance(amount, int | float) and not isinstance(amount, bool) and math.isfinite(amount) and amount != 0


def _extraction_signals(extracted: Mapping[str, Any] | None) -> dict[str, Any]:
  """What the matcher needs of an extraction. A total promoted from the document's single prominent amount (totalSource
  'prominent') fills an editable field, it is not invoice-grade evidence, so it is scored through the prominent amounts; a total a
  person edited has the stamp cleared and counts in full."""
  data = extracted or {}
  invoice, totals = data.get("invoice") or {}, data.get("totals") or {}
  return {
    "supplier": js_trim((data.get("supplier") or {}).get("name") or "") or None,
    "date": invoice.get("invoiceDate"),
    "total": None if data.get("totalSource") == "prominent" else totals.get("total"),
    "vat": totals.get("vatAmount"),
    "currency": (invoice.get("currency") or "SEK").upper(),
    # Documents that are no invoice (bankintyg, avtal) carry no total but often print the amount anyway.
    "prominent_amounts": [amount for amount in data.get("prominentAmounts") or [] if _is_printed_amount(amount)],
  }


def _days_apart(document_date: str | None, row_ms: int | None) -> float:
  """Infinity without a document date, NaN for a date that does not parse (the subtraction of an Invalid Date)."""
  if not document_date:
    return math.inf
  document_ms = js_date_parse_ms(document_date)
  return math.nan if document_ms is None or row_ms is None else abs(document_ms - row_ms) / _DAY_MS


def _by_confidence(a: Mapping[str, Any], b: Mapping[str, Any]) -> float:
  return b["confidence"] - a["confidence"]


def score_underlag_candidates(tx: Mapping[str, Any], items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """scoreUnderlagCandidates: the strongest few of the items for the bank row, best first.

  `tx` is {date, description, merchant_name, amount, currency, amount_sek, exchange_rate}; an item is {id, document_id,
  extracted_data, channel_context, sek_total}, where sek_total is the receipt's total in kronor when the caller resolved a rate for
  it. A candidate tells `amountSource` ('prominent' is weaker evidence than 'total') and `amountAgrees` (the document's amount is the
  row's own sum, not merely near it); a consumer that acts with little human scrutiny takes only the strong kind of both.

  As in Accounted, a receipt date that does not parse makes `confidence` NaN, which passes the floor and keeps its place in the sort
  whatever the amounts and names say. api.common.js_json writes it as null, as JSON.stringify does."""
  if tx.get("amount") is None or not tx.get("date"):
    return []
  amount = to_double(tx["amount"])
  currency = (tx.get("currency") or "SEK").upper()
  sek = amount if currency == "SEK" else to_double(resolve_sek_amount(amount, tx.get("amount_sek"), tx.get("currency"), tx.get("exchange_rate")))
  row_ms = js_date_parse_ms(str(tx["date"]))
  merchant = tx.get("merchant_name") or tx.get("description") or ""
  scored = [candidate for item in items if (candidate := _score(item, amount=amount, currency=currency, sek=sek, row_ms=row_ms, merchant=merchant)) is not None]
  # A document whose amount is the row's own sum wins over one that is only near it, whatever the dates and names add to the near
  # one's score, and the near one is not offered beside it (crm#1962).
  ranked = [candidate for candidate in scored if candidate["amountAgrees"]] or scored
  return sorted(ranked, key=cmp_to_key(_by_confidence))[:CANDIDATE_LIMIT]


def _score(item: Mapping[str, Any], *, amount: float, currency: str, sek: float, row_ms: int | None, merchant: str) -> dict[str, Any] | None:
  extracted = item.get("extracted_data")
  signals = _extraction_signals(extracted)
  total, document_currency, sek_total = signals["total"], signals["currency"], item.get("sek_total")
  # Neither a date nor an amount: a score would be noise dressed as confidence.
  if not signals["date"] and total is None and not signals["prominent_amounts"]:
    return None
  # The matcher compares magnitudes, so the sign is checked here: a purchase from a named seller is never the underlag of money that
  # came in, nor a refund or a credit note of money that went out (crm#1779).
  if not bank_amount_goes_the_way(amount, direction_when_named(underlag_payment_direction(extracted), signals["supplier"])):
    return None

  amount_variance = matcher.amount_variance_for_match(total, document_currency, sek_total, amount, currency, sek)
  date_variance = _days_apart(signals["date"], row_ms)
  # A document without a total falls back to its closest prominent amount. Its date must agree (an avtal that lists 349 kr must not
  # match every later 349 kr charge from the same counterparty), and the confidence is discounted below.
  fallback = None
  if total is None and amount_variance is None and date_variance <= matcher.DATE_TOLERANCE_DAYS:
    fallback = matcher.best_prominent_amount_variance(signals["prominent_amounts"], document_currency, amount, currency, sek)
  if fallback is not None:
    amount_variance = fallback.variance
  # No comparable amount, no candidate: date and merchant alone would score a same-day receipt in another currency as certain.
  if amount_variance is None:
    return None

  similarity = matcher.calculate_merchant_similarity(signals["supplier"], merchant) if signals["supplier"] else 0
  # The rate spread of a converted total is a known error, not a disagreement about the sum.
  converted = document_currency != currency and sek_total is not None
  match = matcher.calculate_match_confidence(
    date_variance,
    amount_variance,
    similarity,
    amount_tolerance=matcher.CONVERTED_AMOUNT_TOLERANCE_PERCENT if converted else matcher.AMOUNT_TOLERANCE_PERCENT,
  )
  confidence, reasons = match.confidence, match.match_reasons
  if fallback is not None:
    confidence = round_ore_double(confidence * matcher.FALLBACK_CONFIDENCE_FACTOR)
    # Name the figure that matched: total_amount stays None, and "Exakt belopp" alone gives nothing to check.
    label = f" ({fallback.label})" if fallback.label else ""
    figure = f" i dokumentet: {intl_decimal(fallback.amount)} {document_currency}{label}"
    reasons = [reason + figure if reason.startswith(("Exakt belopp", "Belopp ±")) else reason for reason in reasons]
  # Written as the TS writes it: a NaN confidence is not below the floor.
  if confidence < CANDIDATE_MIN_CONFIDENCE:
    return None
  compared, compared_sek = (total, sek_total) if fallback is None else (fallback.amount, None)
  return {
    "inbox_item_id": item["id"],
    "document_id": item.get("document_id"),
    "merchant_name": signals["supplier"],
    "receipt_date": signals["date"],
    "total_amount": total,
    "vat_amount": signals["vat"],
    "currency": document_currency,
    "confidence": confidence,
    "amountSource": "total" if fallback is None else "prominent",
    "amountAgrees": matcher.amount_agrees_for_match(compared, document_currency, compared_sek, amount, currency, sek) is True,
    "matchReasons": reasons,
    # The answers already captured for the item travel with it.
    "channelContext": item.get("channel_context"),
  }


async def find_underlag_candidates(session: AsyncSession, company_id: UUID | str, tx: Mapping[str, Any]) -> list[dict[str, Any]]:
  """findUnderlagCandidates: the probable underlag among the company's open inbox items. One already booked, matched elsewhere or
  taken by Arkiv belongs to another event, and a link is permanent, so neither can a document on any verifikat (a reversed one's
  included) go on this row's. A failed read answers none."""
  if tx.get("amount") is None or not tx.get("date"):
    return []
  items: list[dict[str, Any]] = await db.guarded(
    session,
    lambda: db.rows(
      session,
      f"""
      SELECT id, document_id, extracted_data, channel_context FROM invoice_inbox_items
       WHERE company_id = CAST(:company_id AS uuid) {WHERE_INBOX_ITEM_OPEN}
         AND EXISTS (SELECT 1 FROM document_attachments d WHERE d.id = invoice_inbox_items.document_id AND d.journal_entry_id IS NULL)
       ORDER BY created_at DESC LIMIT :limit
      """,
      {"company_id": str(company_id), "limit": _CANDIDATE_SCAN_LIMIT},
    ),
    [],
  )
  return score_underlag_candidates(tx, items)
