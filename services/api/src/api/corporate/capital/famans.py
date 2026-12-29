"""Whether the aktiebok suggests a fåmansföretag (IL 56 kap. 2 §; port of src/lib/bolaget/capital/famans.ts): four or fewer
delägare together hold more than half of the votes. The aktiebok only knows the holders; IL counts close relatives as one
delägare, looks through companies to the people who own them, and has a second test (an independent business area run by one
delägare). So it only suggests an answer: the person confirms it per inkomstår, and the confirmed answer is what KU31 uses."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, TypedDict

from api.money import round_ore, to_double


class FamansDerivation(TypedDict):
  # True when the four largest holders by votes hold more than half of the votes.
  derived: bool
  # Their share of the votes, in percent (two decimals).
  top_four_votes_pct: Decimal
  holders: int


def derive_famansforetag(holders: Sequence[Mapping[str, Any]]) -> FamansDerivation:
  """`holders`: {party_id, votes}."""
  total = sum(h["votes"] for h in holders)
  if total <= 0:
    return {"derived": False, "top_four_votes_pct": Decimal(0), "holders": 0}
  top_four = sum(sorted((h["votes"] for h in holders), reverse=True)[:4])
  pct = round_ore(to_double(top_four) / to_double(total) * 100)
  return {"derived": top_four * 2 > total, "top_four_votes_pct": pct, "holders": len(holders)}
