"""Did the expected money arrive? The rule of src/lib/arkiv/agreements/observe.ts that says which bank row is an expected payment:
findMatch, counterpartyKeys and DATE_TOLERANCE_DAYS, ported ahead by reports.api.11 for the liquidity forecast (stubs/reports.csv).
The rest of the file, observeObligations and its reads, is arkiv.api.01's."""

from collections.abc import Collection, Iterable, Mapping
from typing import Any, Literal, NamedTuple

from api.common.dates import days_between_iso
from api.money import to_double
from api.parties.ledger_key import core_key, ledger_key

DATE_TOLERANCE_DAYS = 10
"""Days before and after a due date a payment may land."""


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
