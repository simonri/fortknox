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
    best: tuple[list[int], float] | None = None
    chosen: list[int] = []

    def walk(start: int, remaining: float, distance: float, size: int = size) -> None:
      nonlocal best
      if len(chosen) == size:
        if remaining == 0 and (best is None or distance < best[1]):
          best = (list(chosen), distance)
        return
      slots_left = size - len(chosen)
      for i in range(start, len(pool) - slots_left + 1):
        candidate, ore = pool[i]
        if ore > remaining:
          continue
        # Nothing smaller than what is left can complete the set once the last slot is being filled.
        if slots_left == 1 and ore != remaining:
          continue
        chosen.append(i)
        walk(i + 1, remaining - ore, distance + candidate["date_distance_days"])
        chosen.pop()

    walk(0, target_ore, 0)
    if best is not None:
      return [pool[i][0] for i in best[0]]
  return None
