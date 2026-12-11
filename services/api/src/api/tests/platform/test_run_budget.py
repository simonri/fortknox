"""Port of src/lib/api/__tests__/run-budget.test.ts (4)."""

import sys

from api.common.run_budget import UNLIMITED_RUN, run_budget


class TestRunBudget:
  def test_lets_work_start_until_the_budget_is_spent_counted_from_the_start_of_the_run(self) -> None:
    now = 1_000
    budget = run_budget(1_000, 180_000, lambda: now)

    assert budget.deadline == 181_000
    assert budget.allows() is True
    now = 181_000
    assert budget.allows() is True
    now = 181_001
    assert budget.allows() is False

  def test_refuses_work_that_needs_longer_than_what_is_left(self) -> None:
    now = 0
    budget = run_budget(0, 100_000, lambda: now)

    now = 60_000
    assert budget.allows(30_000) is True
    assert budget.allows(40_000) is True
    assert budget.allows(40_001) is False

  def test_counts_time_spent_before_the_handler_began_a_late_start_has_less_left(self) -> None:
    budget = run_budget(0, 100_000, lambda: 150_000)

    assert budget.allows() is False

  def test_has_an_unlimited_form_for_callers_that_are_not_a_scheduled_run(self) -> None:
    assert UNLIMITED_RUN.allows() is True
    assert UNLIMITED_RUN.allows(sys.maxsize) is True
