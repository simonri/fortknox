"""Whether a salary run's calculation is current: the one rule the run page, the review step and the approve step share
(port of src/lib/salary/calculation-state.ts, ported early by salary.delta.01).

salary_runs.calculation_params is the run-level snapshot every calculation freezes, never cleared again.
salary_run_employees.calculation_breakdown is the per-employee proof that the engine ran against the current inputs:
every write that changes an input clears it (api.salary.invalidate_calculation), and an employee added after the
calculation arrives without one. Both levels together are the rule (crm#1001).
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

type RunCalculationState = Literal["not_calculated", "stale", "current"]

# The statuses before approval. Past them the calculation is frozen.
PRE_APPROVAL_STATUSES = ("draft", "review")


def roster_rows_without_calculation[T: Mapping[str, Any]](roster: Sequence[T]) -> list[T]:
  """Roster rows the engine has no current calculation for."""
  return [row for row in roster if row.get("calculation_breakdown") is None]


def run_calculation_state(run: Mapping[str, Any], roster: Sequence[Mapping[str, Any]]) -> RunCalculationState:
  """not_calculated: never calculated. stale: an input changed since, so it must be calculated again. current: its
  figures are the calculation of its current inputs."""
  if run.get("calculation_params") is None:
    return "not_calculated"
  if run["status"] in PRE_APPROVAL_STATUSES and roster_rows_without_calculation(roster):
    return "stale"
  return "current"
