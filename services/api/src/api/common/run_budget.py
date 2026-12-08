"""How long a background run may keep starting new work (port of lib/api/run-budget.ts).

A scheduled job is killed at its time limit: no result, no log line, and whatever came after the loop it was in (mails,
a second sweep) never runs. A run that calls another service once per row is at the mercy of that service's slowest
day, however small its row limit: twelve bank reads at 25 s each are a whole 300 s run (the payment status cron,
2026-11-10). So the run carries a budget, asks it before each unit of work, and stops while there is still time to
finish what it started and report what it left. What is left is picked up by the next run, which is why the work is
read oldest first.

The budget is for starting work, not for finishing it: set it far enough inside the time limit that the slowest unit
started at the last moment still ends in time. Times are epoch milliseconds, as `Date.now()`.
"""

import math
import time
from collections.abc import Callable
from dataclasses import dataclass


def _now_ms() -> float:
  return time.time() * 1000


@dataclass(frozen=True, slots=True)
class RunBudget:
  deadline: float
  """Epoch ms after which no new unit of work starts."""
  now: Callable[[], float] = _now_ms

  def allows(self, ms: float = 0) -> bool:
    """Whether a unit of work may still start; with `ms`, one that needs that long before the deadline."""
    return self.now() + ms <= self.deadline


def run_budget(started_at: float, budget_ms: float, now: Callable[[], float] = _now_ms) -> RunBudget:
  return RunBudget(deadline=started_at + budget_ms, now=now)


UNLIMITED_RUN = RunBudget(deadline=math.inf)
"""No limit: a caller that is not a scheduled run (a script, a test of the work itself)."""
