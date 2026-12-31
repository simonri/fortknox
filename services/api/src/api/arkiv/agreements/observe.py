"""Did the expected money arrive? (port of src/lib/arkiv/agreements/observe.ts) Obligations are compared with bank transactions
and marked matched or missed. This only observes: nothing is booked, settled or attached from here; the ledger stays the
arbiter and the booking flows stay the only writers of the journal."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.arkiv import repository
from api.common.dates import add_days_iso, days_between_iso
from api.common.db_error import db_error
from api.documents.repository import Fetched
from api.money import to_double
from api.parties.ledger_key import core_key, ledger_key

DATE_TOLERANCE_DAYS = 10
"""Days before and after a due date a payment may land."""
_MISSED_AFTER_DAYS = 14
"""An expected payment this far past due with nothing arrived is missed."""
_LOOKBACK_DAYS = 45
"""How far back an obligation is still compared, so a late arrival can settle a missed one."""
_LOOKAHEAD_DAYS = 3


@dataclass(slots=True)
class ObserveSummary:
  checked: int = 0
  matched: int = 0
  missed: int = 0


def _rows(fetched: Fetched, failure: str) -> list[dict[str, Any]]:
  if fetched.error is not None:
    raise db_error(fetched.error, failure)
  return fetched.rows


async def observe_obligations(session: AsyncSession, company_id: UUID | str, today: str, *, agreement_ids: Sequence[str] | None = None) -> ObserveSummary:
  """Compares the company's expected payments with its bank rows. `agreement_ids` narrows the run to those agreements'
  obligations: the manual agreements of a company outside the brain rollout are observed without its derived ones."""
  if agreement_ids is not None and not agreement_ids:
    return ObserveSummary()
  window = (add_days_iso(today, -_LOOKBACK_DAYS), add_days_iso(today, _LOOKAHEAD_DAYS))
  obligations = _rows(await repository.obligations_to_observe(session, company_id, *window, agreement_ids), "obligations fetch failed")
  summary = ObserveSummary(checked=len(obligations))
  if not obligations:
    return summary
  found = _rows(await repository.agreement_counterparties(session, [o["agreement_id"] for o in obligations]), "agreements fetch failed")
  agreements = {a["id"]: a for a in found}
  party_ids = [a["counterparty_party_id"] for a in found if a["counterparty_party_id"]]
  parties = {p["id"]: p for p in _rows(await repository.party_identities(session, party_ids), "parties fetch failed")}
  around = (add_days_iso(obligations[0]["due_on"], -DATE_TOLERANCE_DAYS), add_days_iso(obligations[-1]["due_on"], DATE_TOLERANCE_DAYS))
  transactions = _rows(await repository.transactions_between(session, company_id, *around), "transactions fetch failed")

  used: set[UUID] = set()
  for obligation in obligations:
    # An estimate can never be matched on its amount, so its absence proves nothing.
    if obligation["amount_is_estimate"]:
      continue
    agreement = agreements.get(obligation["agreement_id"], {})
    keys = counterparty_keys(parties.get(agreement.get("counterparty_party_id")), agreement.get("counterparty_name"))
    incoming = obligation["direction"] == "in"
    candidates = [t for t in transactions if t["id"] not in used and (t["amount"] > 0 if incoming else t["amount"] < 0)]
    if match := find_match(obligation, candidates, keys):
      used.add(match.transaction["id"])
      _rows(await repository.match_obligation(session, obligation["id"], match.transaction["id"], match.basis), "obligation update failed")
      summary.matched += 1
    elif obligation["status"] == "expected" and days_between_iso(obligation["due_on"], today) > _MISSED_AFTER_DAYS:
      _rows(await repository.miss_obligation(session, obligation["id"]), "obligation update failed")
      summary.missed += 1
  return summary


class ObservedMatch(NamedTuple):
  transaction: Mapping[str, Any]
  basis: Literal["proven", "guessed"]
  """proven: the counterparty is in the bank text. guessed: the only amount hit."""


def find_match(obligation: Mapping[str, Any], transactions: Iterable[Mapping[str, Any]], party_keys: Collection[str]) -> ObservedMatch | None:
  """findMatch: the one transaction that is this payment ({due_on, amount, currency}): same amount to the öre, same currency, within the
  date tolerance, and the counterparty in the bank text (proven). One amount hit with no counterparty anywhere is a guess. Two hits are
  nobody's."""
  key_tokens = [key.split(" ") for key in party_keys]
  expected = to_double(obligation["amount"])
  by_amount = [
    t
    for t in transactions
    if abs(abs(to_double(t["amount"])) - expected) < 0.005
    and ("SEK" if t["currency"] is None else t["currency"]) == obligation["currency"]
    and abs(days_between_iso(obligation["due_on"], t["date"])) <= DATE_TOLERANCE_DAYS
  ]
  by_party = [t for t in by_amount if any(_text_tokens(t).issuperset(tokens) for tokens in key_tokens)]
  if len(by_party) == 1:
    return ObservedMatch(by_party[0], "proven")
  if not by_party and len(by_amount) == 1:
    return ObservedMatch(by_amount[0], "guessed")
  return None


def counterparty_keys(party: Mapping[str, Any] | None, printed_name: str | None) -> set[str]:
  """counterpartyKeys: every name a party is known by, reduced to its core words. A bank text names the party when it contains all the
  words of one of them, in any order: "KVARNEN FASTIGHETS" is Fastighets AB Kvarnen."""
  names = [*(party["alias_keys"] or []), party["display_name"], party["legal_name"]] if party else []
  return {key for name in (*names, printed_name) if name and (key := core_key(ledger_key(name)))}


def _text_tokens(transaction: Mapping[str, Any]) -> set[str]:
  texts = (transaction["description"], transaction["original_description"], transaction["merchant_name"])
  return {word for text in texts if text for word in core_key(ledger_key(text)).split(" ") if word}
