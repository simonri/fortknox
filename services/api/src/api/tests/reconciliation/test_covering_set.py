"""src/lib/reconciliation/__tests__/covering-set.test.ts against api.reconciliation.covering_set (pure)."""

import time
from typing import Any

from api.reconciliation.covering_set import find_exact_covering_set


def c(cid: str, amount: Any, days: int = 0) -> dict[str, Any]:
  return {"id": cid, "amount": amount, "date_distance_days": days}


def ids(found: list[dict[str, Any]] | None) -> list[str] | None:
  return None if found is None else [f["id"] for f in found]


class TestFindExactCoveringSet:
  def test_returns_none_for_an_empty_list_or_a_non_positive_target(self) -> None:
    assert find_exact_covering_set(100, []) is None
    assert find_exact_covering_set(0, [c("a", 100)]) is None
    assert find_exact_covering_set(-100, [c("a", 100)]) is None

  def test_finds_the_single_voucher_of_the_same_amount(self) -> None:
    assert ids(find_exact_covering_set(1000, [c("a", 999), c("b", 1000), c("c", 1)])) == ["b"]

  def test_finds_the_bankgirot_aggregate_two_vouchers_that_sum_to_the_row(self) -> None:
    # The reported case: 62 500 + 25 750 booked by hand, one 88 250 bank row.
    found = ids(find_exact_covering_set(88250, [c("A57", 62500), c("A58", 25750), c("A56", 150)]))
    assert found is not None
    assert sorted(found) == ["A57", "A58"]

  def test_prefers_the_smallest_set_then_the_one_closest_in_date(self) -> None:
    assert ids(find_exact_covering_set(1000, [c("pair-1", 400, 0), c("pair-2", 600, 0), c("single", 1000, 3)])) == ["single"]
    assert ids(find_exact_covering_set(1000, [c("far", 1000, 6), c("near", 1000, 1)])) == ["near"]

  def test_is_exact_to_the_ore_and_never_reads_a_near_miss_as_a_match(self) -> None:
    assert find_exact_covering_set(1000, [c("a", 999.99)]) is None
    assert ids(find_exact_covering_set(1000.01, [c("a", 600), c("b", 400.01)])) == ["a", "b"]
    assert find_exact_covering_set(1000, [c("a", 600), c("b", 400.01)]) is None

  def test_ignores_candidates_larger_than_the_target_or_with_no_amount(self) -> None:
    assert ids(find_exact_covering_set(500, [c("big", 5000), c("zero", 0), c("neg", -500), c("ok", 500)])) == ["ok"]

  def test_stops_at_max_size_and_caps_the_candidate_pool(self) -> None:
    parts = [c("a", 100), c("b", 200), c("c", 300), c("d", 400)]
    assert find_exact_covering_set(1000, parts, max_size=3) is None
    found = find_exact_covering_set(1000, parts, max_size=4)
    assert found is not None
    assert len(found) == 4
    # Pool cap keeps only the two closest rows, so the pair cannot be formed.
    far = [c("near-1", 100, 0), c("near-2", 200, 0), c("far-1", 700, 5)]
    assert find_exact_covering_set(1000, far, max_candidates=2) is None

  def test_handles_a_busy_account_without_blowing_up(self) -> None:
    many = [c(f"v{i}", 100 + (i % 37) * 13, i % 8) for i in range(200)]
    start = time.monotonic()
    found = find_exact_covering_set(100 + 113 + 126 + 139, many)
    assert time.monotonic() - start < 0.5
    assert found is not None
