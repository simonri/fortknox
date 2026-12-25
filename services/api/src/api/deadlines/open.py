"""The one rule for "an open deadline": not completed and not dismissed (port of src/lib/deadlines/open.ts, ported early
by tax.api.01).

A deadline leaves the open set two ways. `is_completed` is set when the user ticks it off or a filing completes it.
`dismissed_at` is the durable opt-out for a system deadline (DELETE /deadlines/{id} keeps the row so the generator does
not recreate it). Either way it must never be listed, counted or called overdue again, in the app or for an agent.

The stored `status` column is not part of the rule: ticking a deadline off leaves the status it had ('overdue'
included), so a reader that trusts the status alone shows finished work as late.
"""

from collections.abc import Mapping
from typing import Any

OPEN_DEADLINES_SQL = "is_completed = false AND dismissed_at IS NULL"
"""filterOpenDeadlines as a WHERE condition on a `deadlines` read (unqualified columns)."""


def is_open_deadline(deadline: Mapping[str, Any]) -> bool:
  """The same rule for a row already in memory."""
  return not deadline["is_completed"] and not deadline.get("dismissed_at")
