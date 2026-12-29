"""One system reminder row in `deadlines`, keyed by source_key, the way the Bolaget registers keep their reminders (port of
src/lib/bolaget/system-deadlines.ts): inserted once, its date, title, priority and notes kept in step while nobody has
completed or dismissed it. The capital events (capital/deadlines.py) and the meetings both write through here."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import days_between_iso
from api.corporate import repository

type InitialDeadlineStatus = Literal["upcoming", "action_needed", "overdue"]


def initial_deadline_status(due_on: str, today: str) -> InitialDeadlineStatus:
  """Upcoming more than two weeks out, action needed within two weeks, overdue once passed (the status engine's thresholds)."""
  days = days_between_iso(today, due_on)
  if days < 0:
    return "overdue"
  return "action_needed" if days <= 14 else "upcoming"


@dataclass(frozen=True, slots=True)
class SystemDeadlineDraft:
  source_key: str
  title: str
  due_on: str
  notes: str
  priority: Literal["critical", "important", "normal"]


async def write_system_deadline(session: AsyncSession, company_id: UUID, draft: SystemDeadlineDraft, row: Mapping[str, Any] | None, today: str) -> None:
  """Insert the reminder when `row` (repository.deadline_by_source_key) is None, otherwise move its date, title, priority and
  notes to the draft's. A person's completion or opt-out stands. Raises on a failed write."""
  now = datetime.now(UTC)
  if row is None:
    await repository.insert_deadline(
      session,
      company_id,
      title=draft.title,
      due_date=date.fromisoformat(draft.due_on),
      priority=draft.priority,
      status=initial_deadline_status(draft.due_on, today),
      status_changed_at=now,
      notes=draft.notes,
      reminder_offsets=[14, 7, 1, 0],
      source_key=draft.source_key,
    )
    return
  if row["is_completed"] or row["dismissed_at"]:
    return
  if row["due_date"] == draft.due_on and row["title"] == draft.title:
    return
  values: dict[str, Any] = {"title": draft.title, "due_date": date.fromisoformat(draft.due_on), "priority": draft.priority, "notes": draft.notes}
  # A moved date gets its status recomputed unless a person is working on it.
  if row["due_date"] != draft.due_on and row["status"] in ("upcoming", "action_needed", "overdue"):
    values |= {"status": initial_deadline_status(draft.due_on, today), "status_changed_at": now}
  await repository.update_deadline(session, company_id, row["id"], values)
