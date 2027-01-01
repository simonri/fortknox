"""How long one bulk approval request keeps starting proposals (port of src/lib/pending-operations/bulk-commit-budget.ts).

The route commits one proposal after another. Accounted's platform killed it at 300 s, which left the proposal it had claimed
in 'committing' with its side-effects unknown; a client or proxy that gives up does the same to the page here. So the route
stops claiming new proposals once the budget is spent and answers the rest as not started; the page sends those again in its
next request.
"""

import time
from collections.abc import Callable

BULK_COMMIT_START_BUDGET_MS = 180_000


def now_ms() -> float:
  return time.monotonic() * 1000


class StartBudget:
  def __init__(self, budget_ms: float = BULK_COMMIT_START_BUDGET_MS, now: Callable[[], float] | None = None) -> None:
    self._now = now or now_ms
    self._budget_ms = budget_ms
    self._started_at = self._now()
    self._started = 0

  def try_start(self) -> bool:
    """True when one more proposal may be claimed now. The first always may, so every request moves the batch forward however
    slow the proposals are."""
    if self._started > 0 and self._now() - self._started_at >= self._budget_ms:
      return False
    self._started += 1
    return True
