"""Deadline status transitions (port of src/lib/deadlines/status-engine.ts):

upcoming --(14 days before)--> action_needed --(by hand)--> in_progress --(by hand)--> submitted --> confirmed
                                    |
                                    '--(the due date has passed)--> overdue
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping.rows import pg_row
from api.common.dates import add_days_iso, days_between_iso, today_iso_stockholm
from api.common.logger import create_logger
from api.deadlines.open import OPEN_DEADLINES_SQL

log = create_logger("deadline-status")

ACTION_NEEDED_THRESHOLD_DAYS = 14
"""A deadline this many days away or closer needs action."""


def days_until_deadline(due_date: str, now: datetime | None = None) -> int:
  """Whole calendar days from today (the Swedish calendar day) to a deadline. Counted on dates, not clock time: a
  millisecond difference rounded up counted 14 days as 15 when the autumn DST change fell in between."""
  return days_between_iso(today_iso_stockholm(now), due_date[:10])


@dataclass(frozen=True, slots=True)
class DeadlineStatusUpdate:
  newly_overdue: int
  newly_action_needed: int

  @property
  def updated(self) -> int:
    return self.newly_overdue + self.newly_action_needed


_MARK_OVERDUE = f"""
  UPDATE deadlines SET status = 'overdue', status_changed_at = now()
   WHERE due_date < CAST(CAST(:today AS text) AS date) AND {OPEN_DEADLINES_SQL} AND status IN ('upcoming', 'action_needed')
  RETURNING id
"""

_MARK_ACTION_NEEDED = f"""
  UPDATE deadlines SET status = 'action_needed', status_changed_at = now()
   WHERE due_date BETWEEN CAST(CAST(:today AS text) AS date) AND CAST(CAST(:threshold AS text) AS date) AND status = 'upcoming' AND {OPEN_DEADLINES_SQL}
  RETURNING id
"""


async def update_deadline_statuses(session: AsyncSession, now: datetime | None = None) -> DeadlineStatusUpdate:
  """Every company's statuses, for the daily job. Both updates are always tried. When either fails this raises after the
  second one, so the run is recorded as failed: logged and answered as done, a run that moved no deadline to overdue
  looked like a quiet day. The caller commits either way: the update that went through stands."""
  # Both bounds are Swedish calendar days: a deadline due today turns overdue on the Swedish day after, whatever the UTC
  # date says.
  today = today_iso_stockholm(now)
  failed: list[str] = []

  async def move(label: str, statement: str, params: dict[str, str]) -> int:
    result = await attempt(session, statement, params)
    if result.error is None:
      return len(result.rows)
    log.error(f"Error updating {label} deadlines:", error=repr(result.error))
    failed.append(f"{label}: {db_message(result.error)}")
    return 0

  update = DeadlineStatusUpdate(
    newly_overdue=await move("overdue", _MARK_OVERDUE, {"today": today}),
    newly_action_needed=await move("action_needed", _MARK_ACTION_NEEDED, {"today": today, "threshold": add_days_iso(today, ACTION_NEEDED_THRESHOLD_DAYS)}),
  )
  if failed:
    raise RuntimeError(f"Deadline status update failed ({'; '.join(failed)}); {update.updated} deadlines were updated")
  return update


@dataclass(frozen=True, slots=True)
class DeadlinesNeedingAttention:
  action_needed: list[dict[str, Any]] = field(default_factory=list)
  overdue: list[dict[str, Any]] = field(default_factory=list)


async def get_deadlines_needing_attention(session: AsyncSession, company_id: UUID | str) -> DeadlinesNeedingAttention:
  """The company's open deadlines that need attention, earliest first; both lists empty when the read fails."""
  result = await attempt(
    session,
    f"""
      SELECT id, title, due_date, tax_deadline_type, status FROM deadlines
       WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND {OPEN_DEADLINES_SQL} AND status IN ('action_needed', 'overdue')
       ORDER BY due_date
    """,
    {"c": str(company_id)},
  )
  if result.error is not None:
    log.error("Error fetching deadlines needing attention:", error=repr(result.error))
    return DeadlinesNeedingAttention()
  rows = [pg_row(row) for row in result.rows]
  return DeadlinesNeedingAttention(
    action_needed=[row for row in rows if row["status"] == "action_needed"], overdue=[row for row in rows if row["status"] == "overdue"]
  )
