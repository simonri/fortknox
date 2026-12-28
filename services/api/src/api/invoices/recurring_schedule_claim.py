"""One run's hold on a recurring schedule (port of src/lib/invoices/recurring-schedule-claim.ts, ported early by
invoicing.delta.04): the claim on last_run_at, its release, the hold of a record whose answer was lost, and the warning
that leaves a schedule for a person.

Every write is a statement that commits on its own, as each PostgREST request did: a claim must be visible to other runs
before this one creates anything. So the functions take a session maker, not a session, and an error from one (at the
statement or at its commit) does not say whether the write landed."""

from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.invoices.insert_row import update_returning

# Opens a session that carries the caller's DBContext; its user commits it.
type RunSessions = Callable[[], AbstractAsyncContextManager[AsyncSession]]

# The last sentence of the warning a run leaves while it may have created an invoice its schedule does not record:
# written with the claim (a run killed at any point after it keeps it), with the hold of a record whose answer was lost,
# and on a kept invoice the schedule does not record. Each write that settles the run replaces it. The cron recognises
# the schedule by it and passes it by: rolling it would write "Ingen faktura skapades" beside a draft that may exist, and
# running it would bill the same period again.
_HELD_FOR_A_PERSON = "Har schemat inte flyttats till nästa körning väntar det tills du har gjort något av detta."


def held_warning(day: str, reason: str | None = None) -> str:
  """The two cases a person can tell apart and the cron cannot, each with its own action: no invoice for the period
  ("Skapa faktura nu" bills it and moves the period on), or an invoice for it (the period start must lie after that
  invoice's period before the schedule runs again; pausing and activating lifts the hold). Nothing else lifts it: a hold
  lifted by a new run date billed the period again on that date (accounted#213)."""
  what = f"Körningen {day} avbröts: {reason}." if reason else f"Körningen {day} avslutades inte."
  return (
    f'{what} Kontrollera om en faktura skapades för perioden. Om ingen skapades: använd "Skapa faktura nu". '
    + "Om en skapades: se till att schemats periodstart (om den är ifylld) ligger efter fakturans period, "
    + f"och pausa och aktivera sedan schemat. {_HELD_FOR_A_PERSON}"
  )


def is_held_for_a_person(warning: str | None) -> bool:
  """Whether the schedule's last run left it for a person (held_warning)."""
  return isinstance(warning, str) and warning.endswith(_HELD_FOR_A_PERSON)


def error_text(error: BaseException) -> str:
  """`error.message` of a failed statement: Postgres's own message, or the exception's."""
  return pg_error_message(error) if isinstance(error, DBAPIError) else str(error)


async def update_schedule(sessions: RunSessions, schedule: Mapping[str, Any], fields: Mapping[str, Any], *, gate: Mapping[str, Any] | None = None) -> bool:
  """One committed UPDATE of the schedule, only while the columns of `gate` still hold its values (None: IS NULL). True
  when a row was written. An error propagates; the write may or may not have landed."""
  gate = gate or {}
  async with sessions() as session:
    rows = await update_returning(
      session,
      "recurring_invoice_schedules",
      dict(fields),
      {"id": schedule["id"], "company_id": schedule["company_id"], **{c: v for c, v in gate.items() if v is not None}},
      "id",
      where_null=[c for c, v in gate.items() if v is None],
    )
    await session.commit()
  return len(rows) > 0


async def write_unless_run_since(sessions: RunSessions, schedule: Mapping[str, Any], fields: Mapping[str, Any]) -> tuple[bool, str | None]:
  """Write `fields` only while the schedule's last_run_at is still the value that was read: a run that claimed or
  recorded the schedule since has moved it on, and what that run wrote stands. Postgres row locking serialises two
  writers, so of two writes made from one read only the first matches. (written, error): the error is the write's own
  failure, after which it may or may not have landed."""
  try:
    return await update_schedule(sessions, schedule, fields, gate={"last_run_at": schedule.get("last_run_at")}), None
  except Exception as e:
    return False, error_text(e)


async def claim_recurring_schedule_run(sessions: RunSessions, schedule: Mapping[str, Any], claim_ts: datetime, extra: Mapping[str, Any] | None = None) -> bool:
  """Claim one run: compare-and-set last_run_at from the value that was read to `claim_ts`. The loser matches zero rows
  and must not spawn an invoice. The hourly job and "Skapa faktura nu" both claim through this, so two jobs, two clicks or
  a click during the job never create two invoices for one run (accounted#58). That holds only while the run's own writes
  move last_run_at off its claim: the record writes a token of its own (accounted#211). Raises when the write fails."""
  written, error = await write_unless_run_since(sessions, schedule, {"last_run_at": claim_ts, **(extra or {})})
  if error is not None:
    raise RuntimeError(f"failed to claim recurring schedule run: {error}")
  return written


async def release_recurring_schedule_run(sessions: RunSessions, schedule: Mapping[str, Any], held_ts: datetime, extra: Mapping[str, Any] | None = None) -> bool:
  """Give a claim back after the run failed: restore the last_run_at that was read, only while the row still holds
  `held_ts` (the claim, or the hold that replaced it). False also when the write failed, which leaves the schedule held:
  never free beside a draft the run may have left."""
  try:
    return await update_schedule(sessions, schedule, {"last_run_at": schedule.get("last_run_at"), **(extra or {})}, gate={"last_run_at": held_ts})
  except Exception:
    return False


async def hold_recurring_schedule_run(
  sessions: RunSessions, schedule: Mapping[str, Any], claim_ts: datetime, hold_ts: datetime, warning: str
) -> Literal["held", "moved", "unknown"]:
  """Hold a run whose record on the schedule may have landed unseen: move the claim on to `hold_ts` and write `warning`,
  only while this run holds the claim. The record is gated on the claim too, so of the two UPDATEs whichever commits
  first wins and the other matches no row. The hold keeps the schedule claimed until a release from `hold_ts` lands.

  'held' when it matched (the record never landed and now never will), 'moved' when it matched no row (the record landed,
  or another run holds the claim), 'unknown' when the write itself failed."""
  try:
    held = await update_schedule(sessions, schedule, {"last_run_at": hold_ts, "last_run_warning": warning}, gate={"last_run_at": claim_ts})
  except Exception:
    return "unknown"
  return "held" if held else "moved"


async def schedule_records_invoice(sessions: RunSessions, schedule: Mapping[str, Any], invoice_id: str) -> bool:
  """Whether the schedule names `invoice_id` as its last invoice: only the run's own record writes that id, so finding it
  proves the record landed. False also when the read fails: nobody can tell, and the caller keeps the invoice."""
  try:
    async with sessions() as session:
      row = await session.execute(
        text(
          "SELECT id FROM recurring_invoice_schedules WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND last_invoice_id = CAST(:i AS uuid)"
        ),
        {"id": str(schedule["id"]), "c": str(schedule["company_id"]), "i": invoice_id},
      )
      return row.first() is not None
  except Exception:
    return False
