"""Which receipt gets proposed for which unbooked card purchase: port of src/lib/receipt-hunt/select.ts
(purchasing.api.05, ported early by purchasing.api.01 for the receipt-hunt routes).

The hunt attaches an underlag to a transaction before it is booked, so the gap never forms: the
attach_document_to_transaction executor sets invoice_inbox_items.matched_transaction_id, and booking the transaction
later propagates that document onto the new verifikat. Chasing already-posted verifikat is deliberately not this job
(the verifikat_missing_document worklist).

Everything here is pure so the ranking and every guard is testable without a database; the caller owns the reads and
the staging write. Amounts are the TS's doubles (floats).
"""

import datetime as dt
import math
import re
from collections.abc import Iterable, Sequence
from typing import Any, NotRequired, TypedDict

from api.agent.context import underlag_candidates
from api.common.js_json import js_number
from api.common.js_regex import js_re
from api.documents.core_receipt_matcher import calculate_merchant_similarity, normalize_for_match
from api.money import js_math_round

# Confidence a candidate must reach to be proposed unattended: a staged proposal reads as "these two belong
# together", so it trades recall for precision; weaker pairs still reach the user through the manual picker.
HUNT_MIN_CONFIDENCE = 0.7

# Above this the arithmetic decides alone.
CERTAIN_CONFIDENCE = 0.8

# Below this nothing is worth a second opinion either.
UNCERTAIN_FLOOR = 0.6

# How far clear the winner must be: two receipts scoring the same against one purchase is a signal (a duplicate, a
# split payment, a recurring sibling), not a tie to break.
AMBIGUITY_MARGIN = 0.05

# Proposals per company per run: the queue drains largest-amount-first over several nights.
MAX_PROPOSALS_PER_RUN = 20

# Vendor names this alike are treated as the same merchant.
FETCH_VENDOR_SIMILARITY = 0.6

# How far a receipt's own date may sit from the charge and still be plausible.
FETCH_DATE_WINDOW_DAYS = 10

# Amounts within this fraction of each other are the same amount.
_AMOUNT_TOLERANCE = 0.01


class HuntTransaction(TypedDict):
  """A transaction the hunt may propose an underlag for (CandidateTransaction + company_id)."""

  id: str
  company_id: str
  date: str | None
  description: str | None
  merchant_name: NotRequired[str | None]
  amount: float | None
  currency: str | None
  amount_sek: NotRequired[float | None]
  exchange_rate: NotRequired[float | None]


class HuntPoolItem(TypedDict):
  """An unconsumed inbox item, already filtered to ones whose document is attachable."""

  id: str
  document_id: str | None
  extracted_data: Any
  channel_context: Any
  sek_total: NotRequired[float | None]


class SuppressionSets(TypedDict):
  claimedTransactionIds: set[str]
  claimedDocumentIds: set[str]
  rejectedPairs: set[str]


def pair_key(transaction_id: str, document_id: str) -> str:
  return f"{transaction_id}:{document_id}"


def _abs_amount(value: Any) -> float:
  return abs(float(value)) if value is not None else 0.0


def select_proposals(
  transactions: Sequence[HuntTransaction],
  pool: Sequence[HuntPoolItem],
  suppression: SuppressionSets,
  limit: int = MAX_PROPOSALS_PER_RUN,
  min_confidence: float = HUNT_MIN_CONFIDENCE,
) -> list[dict[str, Any]]:
  """Rank the pool against each transaction and return the proposals worth staging, largest purchases first (when the
  cap truncates the run, the money that matters most is what gets asked about tonight). `min_confidence` is lowered
  by the caller to collect the band it adjudicates; every other guard still applies."""
  if len(pool) == 0:
    return []
  # A stable sort, as Array.prototype.sort is.
  by_largest_amount = sorted(transactions, key=lambda t: -_abs_amount(t.get("amount")))
  pool_by_id = {item["id"]: item for item in pool}
  proposals: list[dict[str, Any]] = []
  # One receipt settles one purchase: whoever is scored first (the larger amount) keeps it.
  spent_document_ids: set[str] = set()

  for tx in by_largest_amount:
    if len(proposals) >= limit:
      break
    if tx["id"] in suppression["claimedTransactionIds"]:
      continue
    scored = [
      c
      for c in underlag_candidates.score_underlag_candidates(tx, list(pool))
      if c.get("document_id") is not None
      # Never on the prominent-amounts fallback (non-invoice documents): the hunt's thresholds were calibrated for
      # invoice-style totals, and it scans outflows only.
      and c.get("amountSource") != "prominent"
      # Never on a sum that is only near the purchase's: a same-seller document a few kronor off scores well on name and
      # date and is another charge's (crm#1962).
      and c.get("amountAgrees")
      and c["document_id"] not in spent_document_ids
      and c["document_id"] not in suppression["claimedDocumentIds"]
      and pair_key(tx["id"], c["document_id"]) not in suppression["rejectedPairs"]
    ]
    if not scored:
      continue
    winner = scored[0]
    runner_up = scored[1] if len(scored) > 1 else None
    if winner["confidence"] < min_confidence:
      continue
    if runner_up is not None and winner["confidence"] - runner_up["confidence"] < AMBIGUITY_MARGIN:
      continue

    document_id: str = winner["document_id"]
    spent_document_ids.add(document_id)
    item = pool_by_id.get(winner["inbox_item_id"])
    context = item.get("channel_context") if item is not None else None
    mail_hunt = isinstance(context, dict) and context.get("channel") == "mail_hunt"
    proposals.append(
      {
        "mailProvenance": (
          {"mailbox": context.get("mail_mailbox"), "subject": context.get("mail_subject"), "from": context.get("mail_from")}  # type: ignore[union-attr]
          if mail_hunt
          else None
        ),
        "transaction_id": tx["id"],
        "document_id": document_id,
        "inbox_item_id": winner["inbox_item_id"],
        "confidence": winner["confidence"],
        "matchReasons": winner["matchReasons"],
        "merchant_name": winner.get("merchant_name"),
        "receipt_date": winner.get("receipt_date"),
        "total_amount": winner.get("total_amount"),
        "currency": winner.get("currency"),
        "sek_total": (item.get("sek_total") if item is not None else None),
      }
    )
  return proposals


# Payments that cannot have an emailed receipt (salary, tax, employer contributions, VAT, dividends, amortisation,
# interest): money moving on a declaration or an agreement. Deliberately narrow; "skat" matches the bank's truncation,
# "skatt" anywhere in a word and the "löne-" stems as prefixes match the compounds ("Preliminärskatt", "Löneutbetalning").
# JS `\b` without the `u` flag is ASCII (re.ASCII); its `i` still folds ö/Ö and ä/Ä, which re.ASCII does not, so the
# classes name both cases.
_NO_EMAIL_RECEIPT_EXISTS = re.compile(
  r"\bl[oöÖ]n\b|\bl[oöÖ]ner\b|\bl[oöÖ]ne(?:utb|spec|k[oöÖ]rn)|skatt|\bskat\b|\bprel\b|arbetsgivaravg|\bmoms\b|utdelning|amortering"
  + r"|\br[aäÄ]nta\b|egen ins[aäÄ]ttning",
  re.IGNORECASE | re.ASCII,
)

# How a bookkeeper notes the VAT on a purchase, which reads like a tax word and is not one: a rate ("25% moms", "moms
# 25%"), a qualifier ("ingen moms", "omvänd moms", "ej avdragsgill moms") or the liability itself ("omvänd
# skattskyldighet"). A payment of VAT ("Betalning moms", "Skattekonto: moms") is no such note and still matches.
_VAT_NOTE = js_re(
  r"skattskyldig[a-zåäö]*|\bmoms\s+\d+(?:[.,]\d+)?\s*%"
  + r"|(?:\d\s*(?:%|kr|sek|usd|eur)|\b(?:ingen|ej|utan|inkl|exkl|med|omv[aä]nd|svensk|utl[aä]ndsk|(?:s[aä]ljar)?debiterad|avdragsgill|ing[aä]ende))"
  + r"\.?(?:\s+(?:svensk|utl[aä]ndsk|(?:s[aä]ljar)?debiterad|avdragsgill|ing[aä]ende))*\s+moms\b",
  "i",
)


def can_have_email_receipt(description: str | None) -> bool:
  """Whether a mailbox search is worth spending on this purchase (gates only the mail leg)."""
  if not description:
    return True
  return _NO_EMAIL_RECEIPT_EXISTS.search(_VAT_NOTE.sub(" ", description)) is None


def _js_date_ms(value: str) -> float:
  """`new Date(value).getTime()` for the ISO date (or date-time) strings the hunt compares; NaN when unparseable."""
  match = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", value)
  if match:
    year, month, day = (int(g) for g in match.groups())
    if not (1 <= month <= 12 and 1 <= day <= 31):
      return math.nan
    # V8 rolls a day past the month's end over (2026-02-30 is 2026-03-02).
    base = dt.datetime(year, month, 1, tzinfo=dt.UTC) + dt.timedelta(days=day - 1)
    return base.timestamp() * 1000
  try:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
  except ValueError:
    return math.nan
  if parsed.tzinfo is None:
    # A date-time without an offset is local time in JS; the server runs in UTC.
    parsed = parsed.replace(tzinfo=dt.UTC)
  return parsed.timestamp() * 1000


def _days_between(a: str, b: str) -> float:
  return abs(_js_date_ms(a) - _js_date_ms(b)) / 86_400_000


def worth_fetching(doc: dict[str, Any], transactions: Iterable[HuntTransaction], retrieved_for: Iterable[HuntTransaction] = ()) -> bool:
  """Is this mailbox document worth downloading? The gate before a fetch, not the match: an amount that agrees (same
  currency, within 1 %) is close to proof; a vendor that agrees brings a plausible date (or none); a purchase whose
  own search turned the mail up only needs the date."""
  for tx in transactions:
    if tx.get("amount") is None:
      continue
    charged = abs(float(tx["amount"]))  # type: ignore[arg-type]
    if (
      doc.get("amount") is not None
      and (doc.get("currency") or "SEK") == (tx.get("currency") or "SEK")
      and abs(float(doc["amount"]) - charged) <= charged * _AMOUNT_TOLERANCE
    ):
      return True
    if not doc.get("vendor"):
      continue
    similarity = calculate_merchant_similarity(doc["vendor"], tx.get("merchant_name") or tx.get("description") or "")
    if similarity < FETCH_VENDOR_SIMILARITY:
      continue
    # No date on the receipt is missing evidence, not contrary evidence.
    if not doc.get("date") or not tx.get("date"):
      return True
    if _days_between(doc["date"], tx["date"]) <= FETCH_DATE_WINDOW_DAYS:  # type: ignore[arg-type]
      return True
  for tx in retrieved_for:
    if not doc.get("date") or not tx.get("date"):
      continue
    if _days_between(doc["date"], tx["date"]) <= FETCH_DATE_WINDOW_DAYS:  # type: ignore[arg-type]
      return True
  return False


def receipt_identity(doc: dict[str, Any]) -> str:
  """What identifies one purchase's paperwork: the vendor, the total (öre) and the date. The date keeps a monthly
  subscription from reading as one duplicate forever. Without a vendor, the message and the file."""
  vendor = normalize_for_match(doc.get("vendor") or "").strip()
  if vendor and doc.get("amount") is not None:
    amount = js_math_round(float(doc["amount"]) * 100) / 100
    return f"v1::{vendor}::{js_number(amount)}::{(doc.get('currency') or 'SEK').lower()}::{doc.get('date') or ''}"
  return f"v1::file::{(doc.get('messageId') or '').lower()}::{(doc.get('attachmentName') or '').lower()}"
