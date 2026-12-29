"""A dividend split over the holders of the aktiebok on the decisive day (port of src/lib/bolaget/capital/dividend-math.ts).

Two ways to state a dividend, as a stämma does (ABL 18:3 asks for the amount per share):
  - per share: each holder gets amount_per_share x their shares, rounded to the öre; the dividend's total is the sum of those
    amounts, so the verifikat and the payouts agree to the öre.
  - a total: split in proportion to the shares, in whole öre, by the largest remainder method. Every holder first gets the öre
    their exact share rounds down to; the öre left over go one each to the holders with the largest fractions, ties to the
    larger holding and then by party id, so the split always sums to the total and the same register always splits the same way.

Only the classes the dividend covers count (all when none are named). A holder whose part rounds to 0 öre is left out (a
distribution row is always a positive amount)."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, TypedDict

from api.money import Number, round_ore, sum_ore, to_double


class ClassShares(TypedDict):
  share_class_id: str
  code: str
  shares: int


class PerShareAmount(TypedDict):
  kind: Literal["per_share"]
  amount_per_share: Number


class TotalAmount(TypedDict):
  kind: Literal["total"]
  total: Number


type DividendAmount = PerShareAmount | TotalAmount


class DistributionRow(TypedDict):
  party_id: str
  share_count: int
  amount: Decimal
  by_class: list[ClassShares]


class DividendSplit(TypedDict):
  total: Decimal
  total_shares: int
  # The amount per share as stated; None for a dividend stated as a total.
  amount_per_share: Number | None
  rows: list[DistributionRow]


def split_dividend(holders: Sequence[Mapping[str, Any]], amount: DividendAmount, share_class_ids: Sequence[str] | None) -> DividendSplit:
  """`holders`: {party_id, by_class: [{share_class_id, code, shares}]}."""
  counted: list[tuple[str, int, list[ClassShares]]] = []
  for holder in holders:
    by_class: list[ClassShares] = [
      {"share_class_id": c["share_class_id"], "code": c["code"], "shares": c["shares"]}
      for c in holder["by_class"]
      if (not share_class_ids or c["share_class_id"] in share_class_ids) and c["shares"] > 0
    ]
    if by_class:
      counted.append((holder["party_id"], sum(c["shares"] for c in by_class), by_class))
  total_shares = sum(shares for _, shares, _ in counted)
  if total_shares == 0:
    return {"total": Decimal(0), "total_shares": 0, "amount_per_share": None, "rows": []}

  def row(party_id: str, shares: int, part: Decimal, by_class: list[ClassShares]) -> DistributionRow:
    return {"party_id": party_id, "share_count": shares, "amount": part, "by_class": by_class}

  if amount["kind"] == "per_share":
    per_share = amount["amount_per_share"]
    rows = [row(party_id, shares, round_ore(to_double(per_share) * shares), by_class) for party_id, shares, by_class in counted]
    rows = [r for r in rows if r["amount"] > 0]
    return {"total": sum_ore(r["amount"] for r in rows), "total_shares": total_shares, "amount_per_share": per_share, "rows": rows}

  total_ore = int(round_ore(amount["total"]) * 100)
  parts = [(party_id, shares, *divmod(total_ore * shares, total_shares), by_class) for party_id, shares, by_class in counted]
  left = total_ore - sum(base for _, _, base, _, _ in parts)
  by_fraction = sorted(parts, key=lambda p: (-p[3], -p[1], p[0]))
  extra = {party_id for party_id, *_ in by_fraction[: max(left, 0)]}
  split = [row(party_id, shares, Decimal(base + (party_id in extra)) / 100, by_class) for party_id, shares, base, _, by_class in parts]
  return {
    "total": Decimal(total_ore) / 100,
    "total_shares": total_shares,
    "amount_per_share": None,
    "rows": [r for r in split if r["amount"] > 0],
  }
