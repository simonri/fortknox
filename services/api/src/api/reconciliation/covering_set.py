"""Exact subset sum over a short candidate list (port of src/lib/reconciliation/covering-set.ts): which posted bank legs,
taken together, add up to one bank row to the öre.

A bank feed can deliver several affärshändelser as ONE row (a Bankgirot daily aggregate, a lump payout), each already
booked on its own; the exact sum is a deterministic signal that needs no counterparty text. Pure, like the TS.

Search order is smallest set first (one voucher beats two), and within one size the set closest in date to the bank
row. The candidate list is capped (closest in date first) before the search, so a busy account cannot make the
combinatorics unbounded.

A candidate is a mapping with `id`, `amount` (positive, in the unit the target is stated in) and `date_distance_days`
(|candidate date - bank row date| in whole days); it is returned as passed, other keys included (the TS's
`T extends CoveringCandidate`).
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.money import js_math_round, to_double

DEFAULT_MAX_SIZE = 4
DEFAULT_MAX_CANDIDATES = 40


def _to_ore(amount: Decimal | float | int | str) -> float:
  """`Math.round(amount * 100)` on the double the TS held."""
  return js_math_round(to_double(amount) * 100)


def find_exact_covering_set[T: Mapping[str, Any]](
  target: Decimal | float | int | str,
  candidates: Sequence[T],
  *,
  max_size: int | None = None,
  max_candidates: int | None = None,
) -> list[T] | None:
  """findExactCoveringSet: the best set of candidates whose amounts sum exactly to `target` (to the öre), or None
  when no set of at most `max_size` (default 4) does. Candidates with a non-positive amount never take part; the target
  must be positive (callers pass the absolute value of the bank row)."""
  size_cap = max(1, DEFAULT_MAX_SIZE if max_size is None else max_size)
  pool_cap = max(1, DEFAULT_MAX_CANDIDATES if max_candidates is None else max_candidates)
  target_ore = _to_ore(target)
  if target_ore <= 0:
    return None

  entries = [(c, _to_ore(c["amount"])) for c in candidates]
  entries = [e for e in entries if 0 < e[1] <= target_ore]
  # dateDistanceDays ascending, then the larger amount first, then the id.
  entries.sort(key=lambda e: (e[0]["date_distance_days"], -e[1], str(e[0]["id"])))
  pool = entries[:pool_cap]

  for size in range(1, min(size_cap, len(pool)) + 1):
    best = _Search(pool, size).run(target_ore)
    if best is not None:
      return [pool[i][0] for i in best]
  return None


class _Search[T: Mapping[str, Any]]:
  """One size of the walk: the first set (in walk order) with the smallest summed date distance, as indices."""

  def __init__(self, pool: list[tuple[T, float]], size: int) -> None:
    self.pool = pool
    self.size = size
    self.chosen: list[int] = []
    self.best: tuple[list[int], float] | None = None

  def run(self, target_ore: float) -> list[int] | None:
    self._walk(0, target_ore, 0)
    return None if self.best is None else self.best[0]

  def _walk(self, start: int, remaining: float, distance: float) -> None:
    if len(self.chosen) == self.size:
      if remaining == 0 and (self.best is None or distance < self.best[1]):
        self.best = (list(self.chosen), distance)
      return
    slots_left = self.size - len(self.chosen)
    for i in range(start, len(self.pool) - slots_left + 1):
      candidate, ore = self.pool[i]
      if ore > remaining:
        continue
      # Nothing smaller than what is left can complete the set once the last slot is being filled.
      if slots_left == 1 and ore != remaining:
        continue
      self.chosen.append(i)
      self._walk(i + 1, remaining - ore, distance + candidate["date_distance_days"])
      self.chosen.pop()
