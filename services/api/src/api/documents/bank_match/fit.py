"""Whether a document plainly belongs to another purchase than the bank row it is about to be linked to (port of
src/lib/documents/bank-match/fit.ts): the check the doors that pair a document with a transaction run before the
pairing (lib/transactions/document-attach.ts, and lib/documents/inbox-match.ts through document_fit_gate, passed in:
the comparison lives here, in the inbox block, beside the matchers it shares its tolerances with).

crm#1479: an invoice of 90 EUR from one seller was dropped on a bank row of 202.78 kr from another, and became
underlag on that row's verifikat when it was booked, where BFL keeps it. Nothing in the pairing looked at the two
sides.

crm#1779: a copy of a purchase receipt could be paired with the refund of that purchase, money that came in, because
nothing compared the signs: the amounts agree as magnitudes and so does the seller.

A mismatch is either of two things. The money goes the other way: a purchase (an invoice, a receipt) from a named
seller on a row where money came in, or a credit note or a refund on a row where money went out
(../underlag-bank-candidates.ts bankAmountGoesTheWay, the comparison the matchers make), whatever the amounts say. A
document that names no seller says nothing about direction (directionWhenNamed): the reading leaves the company itself
out as seller, so it is often the company's own invoice to a customer, paid by money coming in. Or the document asks
for MORE than the row paid, beyond the converted-amount tolerance the bank matchers use, AND no name it carries
agreeing with the row's texts (the bank matchers' NAME_AGREEMENT). Either alone is everyday: one invoice paid in parts
or several payments on one statement (amount), a bank text that never names the seller ("Kortköp", "Utlägg", a
person's name). A document asking for LESS is never a mismatch: one row may carry several documents. Measured over
every pairing in production on 2026-10-27, both together still held for 74 of 5 667 (most of them one document
covering several rows), so a mismatch is not refused outright: the caller states that it belongs anyway (a reason
from an agent, a confirmation from a person) and the pairing goes ahead.

No verdict (None) whenever a side cannot be read: a document that is not an invoice, receipt or credit note, no
amount, no names; and, for the amount, no row text or no rate for a currency the row does not carry. The automatic
matchers cannot propose such a pair at all: match on arrival requires the amounts to agree (./decide.ts) and the
receipt hunt's confidence stays below its floor once the amount disagrees (lib/documents/core-receipt-matcher.ts
calculateMatchConfidence).

The amounts are compared on the doubles the TS held (`to_double`), as the matchers that set the tolerance compare them.
"""

import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, TypedDict, TypeGuard

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.common.format import format_currency
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.currency import currency_utils, riksbanken
from api.documents.bank_match.decide import NAME_AGREEMENT
from api.documents.bank_match.facts import BankMatchFacts, bank_match_facts
from api.documents.core_receipt_matcher import CONVERTED_AMOUNT_TOLERANCE_PERCENT, calculate_merchant_similarity
from api.documents.reading import load as reading_load
from api.documents.underlag_bank_candidates import bank_amount_goes_the_way, direction_when_named
from api.money import Number, to_double

# The bank row as the check reads it: amount, and optionally currency, amount_sek, exchange_rate, instructed_amount,
# instructed_currency, merchant_name, description, original_description, date.
type FitRow = Mapping[str, Any]


class DocumentRowMismatch(TypedDict):
  """Both sides of a mismatch, for the refusal and the person who decides."""

  # What disagrees. direction: the money goes the other way (a purchase on money in, a credit note or refund on money
  # out). other_purchase: the document asks for more than the row paid and names another seller.
  kind: Literal["direction", "other_purchase"]
  # out: the document is a purchase; in: a credit note or a refund.
  document_direction: Literal["out", "in"]
  document_vendor: str
  document_amount: Number
  document_currency: str
  # The document's amount in kronor, when it had to be converted to compare.
  document_amount_sek: Number | None
  # What the bank row says; None only on a direction mismatch, which needs no text.
  transaction_text: str | None
  transaction_amount: Number
  transaction_currency: str


def _row_texts(row: FitRow) -> list[str]:
  return [t for t in (row.get("merchant_name"), row.get("description"), row.get("original_description")) if isinstance(t, str) and js_trim(t) != ""]


def _row_currency(row: FitRow) -> str:
  return (row.get("currency") or "SEK").upper()


@dataclass(frozen=True)
class _Comparable:
  document: float
  row: float
  document_sek: Number | None


def _comparable_amounts(facts: BankMatchFacts, row: FitRow, document_sek: Number | None) -> _Comparable | None:
  """The two amounts in one currency: the document's own and the row's, or the row's instructed (original) amount when
  it was paid in the document's currency, or both in kronor. None when they cannot be compared."""
  row_currency = _row_currency(row)
  if facts["currency"] == row_currency:
    return _Comparable(to_double(facts["amount"]), abs(to_double(row["amount"])), None)
  instructed = (row.get("instructed_currency") or "").upper()
  if instructed == facts["currency"] and row.get("instructed_amount") is not None:
    return _Comparable(to_double(facts["amount"]), abs(to_double(row["instructed_amount"])), None)
  if document_sek is None:
    return None
  row_sek = currency_utils.resolve_sek_amount_or_null(row["amount"], row.get("amount_sek"), row_currency, row.get("exchange_rate"))
  if row_sek is None:
    return None
  return _Comparable(to_double(document_sek), abs(to_double(row_sek)), document_sek)


def document_row_mismatch(facts: BankMatchFacts | None, row: FitRow, document_sek: Number | None) -> DocumentRowMismatch | None:
  """The verdict, pure: `document_sek` is the document's amount in kronor (itself for a kronor document, through a
  rate otherwise), or None without a rate."""
  if not facts or len(facts["names"]) == 0:
    return None
  texts = _row_texts(row)
  # Number(row.amount): a missing amount is 0, so it says nothing about direction.
  row_amount = to_double(row["amount"]) if row.get("amount") is not None else 0.0
  # The money goes the other way, whatever the amounts say: a purchase receipt and the refund of it agree on the
  # amount and the seller (crm#1779).
  direction = direction_when_named(facts["direction"], facts["names"][0])
  if math.isfinite(row_amount) and row_amount != 0 and not bank_amount_goes_the_way(row_amount, direction):
    return {
      "kind": "direction",
      "document_direction": facts["direction"],
      "document_vendor": facts["names"][0],
      "document_amount": facts["amount"],
      "document_currency": facts["currency"],
      "document_amount_sek": None,
      "transaction_text": texts[0] if texts else None,
      "transaction_amount": row["amount"],
      "transaction_currency": _row_currency(row),
    }
  if len(texts) == 0:
    return None
  amounts = _comparable_amounts(facts, row, document_sek)
  if not amounts or amounts.row == 0:
    return None
  if amounts.document <= amounts.row * (1 + CONVERTED_AMOUNT_TOLERANCE_PERCENT):
    return None
  if any(calculate_merchant_similarity(name, text) >= NAME_AGREEMENT for name in facts["names"] for text in texts):
    return None
  return {
    "kind": "other_purchase",
    "document_direction": facts["direction"],
    "document_vendor": facts["names"][0],
    "document_amount": facts["amount"],
    "document_currency": facts["currency"],
    "document_amount_sek": amounts.document_sek,
    "transaction_text": texts[0],
    "transaction_amount": row["amount"],
    "transaction_currency": _row_currency(row),
  }


log = create_logger("documents/bank-match/fit")

# Riksbanken's rate for a currency on a day, or None. Defaults to fetch_exchange_rate with the shared cache.
type RateFor = Callable[[str, str], Awaitable[Number | None]]


async def find_document_row_mismatch(
  session: AsyncSession, company_id: Any, document_id: str, row: FitRow, *, rate_for: RateFor | None = None
) -> DocumentRowMismatch | None:
  """Read the document (its one reading) and decide. Never raises: a read that fails is no verdict, and the pairing is
  judged as it was before this check."""
  try:
    reading = await reading_load.load_document_reading(session, company_id, {"documentId": document_id})
    today = today_iso_stockholm()
    facts = bank_match_facts(reading, None, today)
    if not facts:
      return None
    document_sek: Number | None = facts["amount"] if currency_utils.is_kronor_currency(facts["currency"]) else None
    needs_rate = document_sek is None and facts["currency"] != _row_currency(row) and (row.get("instructed_currency") or "").upper() != facts["currency"]
    if needs_rate:
      if rate_for is None:

        async def rate_for(currency: str, iso_date: str) -> Number | None:
          rate = await riksbanken.fetch_exchange_rate(currency, iso_date, session)  # type: ignore[arg-type]
          return rate["rate"] if rate and to_double(rate["rate"]) > 0 else None

      rate = await rate_for(facts["currency"], facts["issue_date"] or row.get("date") or today)
      document_sek = currency_utils.sek_of_foreign(facts["amount"], rate) if rate is not None else None
    return document_row_mismatch(facts, row, document_sek)
  except Exception as err:
    # The pairing is judged as it was before this check; the trace says why.
    log.warn("document fit check skipped: the document could not be read", {"document_id": document_id, "reason": str(err)})
    return None


def format_mismatch_sv(mismatch: DocumentRowMismatch) -> str:
  """The refusal in Swedish, naming both sides so the person or agent can tell at once whether the document belongs
  here."""
  document_amount = format_currency(mismatch["document_amount"], mismatch["document_currency"])
  in_kronor = f" (cirka {format_currency(mismatch['document_amount_sek'], 'SEK')})" if mismatch["document_amount_sek"] is not None else ""
  row_amount = format_currency(mismatch["transaction_amount"], mismatch["transaction_currency"])
  if mismatch["kind"] == "direction":
    row = f"{mismatch['transaction_text']} på {row_amount}" if mismatch["transaction_text"] else row_amount
    if mismatch["document_direction"] == "out":
      return (
        f"Underlaget och transaktionen går åt olika håll: underlaget är ett köp från {mismatch['document_vendor']} på {document_amount}, "
        + f"som betalas med pengar ut, men transaktionen ({row}) är pengar in. "
        + "Koppla det bara om det verkligen hör hit."
      )
    return (
      "Underlaget och transaktionen går åt olika håll: underlaget är en kreditering eller återbetalning från "
      + f"{mismatch['document_vendor']} på {document_amount}, som kommer in på kontot, men transaktionen ({row}) är pengar ut. "
      + "Koppla det bara om det verkligen hör hit."
    )
  return (
    f"Underlaget verkar höra till ett annat köp: det är från {mismatch['document_vendor']} på {document_amount}{in_kronor}, "
    + f"men transaktionen är {mismatch['transaction_text']} på {row_amount}. "
    + "Koppla det bara om det verkligen hör hit, till exempel en faktura som betalas i flera delar."
  )


def is_mismatch_reason(value: object) -> TypeGuard[str]:
  """A stated reason that lets a mismatching pairing through: a few words, not a flag."""
  return isinstance(value, str) and len(js_trim(value)) >= 3


# A pairing refused because the document plainly belongs to another purchase.
class DocumentFitRefusal(TypedDict):
  code: Literal["DOC_ROW_MISMATCH"]
  details: dict[str, Any]
  messageSv: str


def document_fit_gate(
  session: AsyncSession, company_id: Any, mismatch_reason: object, *, rate_for: RateFor | None = None
) -> Callable[[str, FitRow], Awaitable[DocumentFitRefusal | None]]:
  """The check a door runs before pairing `document_id` with a bank row: a refusal when the document plainly belongs
  to another purchase and no reason was stated, else None (a stated reason lets the pairing through). Built by the
  caller and passed to the pairing, so the kernel's match_inbox_item_transaction needs no import of this block."""

  async def gate(document_id: str, row: FitRow) -> DocumentFitRefusal | None:
    mismatch = await find_document_row_mismatch(session, company_id, document_id, row, rate_for=rate_for)
    if not mismatch:
      return None
    if is_mismatch_reason(mismatch_reason):
      log.info("document fit: mismatch confirmed by the caller", {"document_id": document_id})
      return None
    return {"code": "DOC_ROW_MISMATCH", "details": {**mismatch}, "messageSv": format_mismatch_sv(mismatch)}

  return gate
