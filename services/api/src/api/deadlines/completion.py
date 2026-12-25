"""Ticking a deadline off, or putting it back on the list, and the list an agent picks the deadline from (port of
src/lib/deadlines/completion.ts, ported early by tax.api.01).

One rule for every door: the dashboard (POST /deadlines/{id}/complete) and the operations deadlines.complete and
deadlines.list, which the MCP tools are generated from.

The rule:
  - the deadline is the company's and not dismissed. A dismissed system deadline is hidden everywhere (deadlines/open),
    so it is not found here either;
  - the caller names the state it wants. Asking for the state the deadline already has changes nothing: completed_at
    keeps the moment it was first ticked off (or the filing date a recorded moms or AGI filing gave it);
  - only is_completed and completed_at move. The stored status column follows the filing flow and the nightly status job,
    not this tick, so no reader here hands it out next to is_completed: a deadline ticked off after its date keeps status
    'overdue' in the row;
  - a machine door (`protect_confirmed`) never puts back a deadline whose filing Skatteverket confirmed through the
    connection (status 'confirmed'), the rule vat-filings.unmark already holds. A person in the dashboard still may.

No verifikat, period or filing is touched: a deadline is a reminder.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, failure
from api.bookkeeping.rows import pg_row
from api.common.dates import days_between_iso, is_past_due, today_iso_stockholm
from api.common.invariants.uuid import is_uuid
from api.deadlines.open import OPEN_DEADLINES_SQL
from api.deadlines.rows import DEADLINE_COLUMNS, deadline_with_customer, read_deadline
from api.invoices.service import OperationOutcome


def summarize_deadline(row: Mapping[str, Any], today: str | None = None) -> dict[str, Any]:
  """A deadline as an agent sees it: no stored status, see the module docstring. `overdue` is open and past its due date
  (the due date itself is still on time); `days_until_due` is Swedish calendar days from today, negative once it has
  passed."""
  today = today or today_iso_stockholm()
  return {
    "deadline_id": row["id"],
    "title": row["title"],
    "due_date": row["due_date"],
    "due_time": row.get("due_time"),
    "deadline_type": row["deadline_type"],
    "tax_deadline_type": row.get("tax_deadline_type"),
    "tax_period": row.get("tax_period"),
    "priority": row["priority"],
    "source": row["source"],
    "is_completed": bool(row["is_completed"]),
    "completed_at": row.get("completed_at"),
    "overdue": not row["is_completed"] and is_past_due(row["due_date"], today),
    "days_until_due": days_between_iso(today, row["due_date"]),
    "notes": row.get("notes"),
  }


def deadline_not_found(deadline_id: str) -> OperationOutcome:
  return failure("DEADLINE_NOT_FOUND", details={"deadline_id": deadline_id})


async def find_listed_deadline(session: AsyncSession, company_id: UUID | str, deadline_id: str) -> OperationOutcome:
  """The company's deadline by id while it is still on its list (`data`: the row with its customer). A dismissed system
  deadline is hidden everywhere, so it is not found; neither is a malformed id, which is answered without a read. Shared
  with the removal (deadlines/removal)."""
  if not is_uuid(deadline_id):
    return deadline_not_found(deadline_id)
  found = await read_deadline(session, company_id, deadline_id, listed_only=True)
  if found.error is not None:
    return failure("UNKNOWN_ERROR", error=found.error)
  if found.first is None:
    return deadline_not_found(deadline_id)
  return OperationOutcome(ok=True, data=deadline_with_customer(found.first))


def deadline_preview_head(row: Mapping[str, Any]) -> dict[str, Any]:
  """Which deadline a dry run is about: the head of every preview here and in the removal."""
  return {
    "deadline_id": row["id"],
    "title": row["title"],
    "due_date": row["due_date"],
    "tax_deadline_type": row.get("tax_deadline_type"),
    "tax_period": row.get("tax_period"),
  }


@dataclass(frozen=True, slots=True)
class DeadlineCompletion:
  deadline: dict[str, Any]
  changed: bool
  """False when the deadline already had the requested state and nothing was written."""


async def set_deadline_completion(
  session: AsyncSession, company_id: UUID | str, deadline_id: str, *, is_completed: bool | None = None, dry_run: bool, protect_confirmed: bool = False
) -> OperationOutcome:
  """Sets a deadline's completion (`data`: DeadlineCompletion). `is_completed` None flips the current state: the
  dashboard's body-less call, which no machine door offers (an agent that retries a toggle would undo its own tick)."""
  found = await find_listed_deadline(session, company_id, deadline_id)
  if not found.ok:
    return found
  existing = found.data

  was_completed = bool(existing["is_completed"])
  target = not was_completed if is_completed is None else is_completed
  changed = target != was_completed
  if protect_confirmed and changed and not target and existing["status"] == "confirmed":
    return failure("DEADLINE_CONFIRMED_BY_SKATTEVERKET", details={"deadline_id": existing["id"]})

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        **deadline_preview_head(existing),
        "current": {"is_completed": was_completed, "completed_at": existing["completed_at"]},
        "is_completed": target,
        "effect": "unchanged" if not changed else "mark_completed" if target else "mark_not_completed",
      },
    )
  if not changed:
    return OperationOutcome(ok=True, data=DeadlineCompletion(deadline=existing, changed=False))

  updated = await attempt(
    session,
    """
      UPDATE deadlines SET is_completed = :target, completed_at = :at
       WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = CAST(CAST(:c AS text) AS uuid)
      RETURNING id
    """,
    {"target": target, "at": datetime.now(UTC) if target else None, "id": existing["id"], "c": str(company_id)},
  )
  if updated.error is None and updated.rows:
    updated = await read_deadline(session, company_id, existing["id"])
  if updated.error is not None:
    return failure("UNKNOWN_ERROR", error=updated.error)
  if updated.first is None:
    # Deleted between the read and the write.
    return deadline_not_found(deadline_id)
  return OperationOutcome(ok=True, data=DeadlineCompletion(deadline=deadline_with_customer(updated.first), changed=True))


DEADLINE_LIST_DEFAULT_LIMIT = 100
DEADLINE_LIST_MAX_LIMIT = 500

_STATUS_SQL = {"open": OPEN_DEADLINES_SQL, "completed": "dismissed_at IS NULL AND is_completed = true", "all": "dismissed_at IS NULL"}


async def list_deadlines(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  status: Literal["open", "completed", "all"],
  due_from: str | None = None,
  due_to: str | None = None,
  limit: int,
) -> OperationOutcome:
  """The company's deadlines by due date, earliest first (`data`: {deadlines, has_more}). Dismissed deadlines are never
  listed; `open` is the one open rule (deadlines/open)."""
  conditions = [_STATUS_SQL[status]]
  # One row beyond the limit answers has_more without a count.
  params: dict[str, Any] = {"c": str(company_id), "limit": limit + 1}
  if due_from:
    conditions.append("due_date >= CAST(CAST(:from AS text) AS date)")
    params["from"] = due_from
  if due_to:
    conditions.append("due_date <= CAST(CAST(:to AS text) AS date)")
    params["to"] = due_to
  result = await attempt(
    session,
    f"""
      SELECT {DEADLINE_COLUMNS} FROM deadlines d
       WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND {" AND ".join(conditions)}
       ORDER BY due_date, id LIMIT :limit
    """,
    params,
  )
  if result.error is not None:
    return failure("UNKNOWN_ERROR", error=result.error)
  today = today_iso_stockholm()
  return OperationOutcome(
    ok=True, data={"deadlines": [summarize_deadline(pg_row(row), today) for row in result.rows[:limit]], "has_more": len(result.rows) > limit}
  )
