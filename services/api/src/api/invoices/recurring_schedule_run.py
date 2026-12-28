# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""One run of a recurring schedule (port of src/lib/invoices/recurring-schedule-run.ts, ported early by
invoicing.delta.04): the claim, the invoice, its record on the schedule before the send, and what a run that does not
finish leaves behind. The hourly job and "Skapa faktura nu" both run through this, so the two doors that create a
recurring invoice record their run the same way (accounted#213).

What stays with each door is passed in: which schedules it runs, whether the run moves next_run_date on, and what a run
given back leaves.

A run is several transactions, as it was several PostgREST requests: the claim must be visible to other runs before the
invoice is created, and the record durable before an email leaves. So it runs in sessions of its own (`sessions`), never
in a request's one transaction; a request opens them with `sessions_beside`."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.common.db import DBContext, current_db_context, set_session_context
from api.invoices import recurring_schedule_service
from api.invoices.recurring_placeholders import advance_period_start
from api.invoices.recurring_run_date import get_stockholm_date_hour
from api.invoices.recurring_schedule_claim import (
  RunSessions,
  claim_recurring_schedule_run,
  error_text,
  held_warning,
  hold_recurring_schedule_run,
  release_recurring_schedule_run,
  schedule_records_invoice,
  update_schedule,
  write_unless_run_since,
)
from api.invoices.recurring_schedule_service import ExecuteResult, RecurringInvoiceKeptError, RecurringRecordNotLandedError

# Shown from the moment an auto-send invoice exists until its send has answered.
SEND_NOT_CONFIRMED_WARNING = "Fakturan skapades, men utskicket blev inte bekräftat. Kontrollera fakturan och skicka den manuellt om den inte har gått iväg."


@dataclass(frozen=True, slots=True)
class RecurringRunOutcome:
  """claimed False: another run holds the schedule, and nothing was created (`result` is None)."""

  claimed: bool
  result: ExecuteResult | None = None


def now_utc() -> datetime:
  """`Date.now()`; tests pin it."""
  return datetime.now(UTC)


def _later_than(instant: datetime) -> datetime:
  """`new Date(Math.max(Date.now(), instant + 1))`: a token of its own, after `instant`."""
  return max(now_utc(), instant + timedelta(milliseconds=1))


def sessions_beside(session: AsyncSession) -> RunSessions:
  """Sessions of their own beside a request's session, in its DBContext: a new connection on the engine, or a savepoint
  on the test's connection."""
  maker = async_sessionmaker(bind=session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
  ctx = current_db_context(session) or DBContext()

  @asynccontextmanager
  async def open_session() -> AsyncIterator[AsyncSession]:
    async with maker() as own:
      await set_session_context(own, ctx)
      yield own

  return open_session


def _reason(error: BaseException) -> str:
  """The failure as the schedule's warnings quote it: a sentence written for the user ends in a full stop of its own,
  and the warnings add one."""
  return error_text(error)[:300].removesuffix(".")


async def run_recurring_schedule(
  sessions: RunSessions,
  schedule: dict[str, Any],
  *,
  now: datetime,
  suppress_auto_send: bool,
  given_back_warning: Callable[[str], str | None],
  log: Any,
  next_run_date: str | None = None,
) -> RecurringRunOutcome:
  """Claim the run, create the invoice, record it on the schedule before the send, and settle whatever went wrong.

  `now` is the claim token, and the day the invoice is dated and the warnings name. `next_run_date` is written with the
  record; without it the record leaves the date as it is. `given_back_warning(reason)` is what a run that is given back
  leaves: nothing was created, or what was created is confirmed gone.

  Raises once the schedule is settled as far as it can be: the claim write's failure (nothing claimed);
  RecurringInvoiceKeptError (the invoice is in place, or may be; unless the record landed, the schedule is held for a
  person); RecurringRecordNotLandedError (its draft is confirmed gone; the run is given back from the hold, when it holds
  one); anything else (no invoice remains; the run is given back)."""
  schedule_id = str(schedule["id"])
  day, _ = get_stockholm_date_hour(now)

  # The claim writes the warning a person reads if this run never finishes: until the record or a release replaces it, a
  # kill at any point leaves the schedule held, never free beside an invoice it may not record.
  if not await claim_recurring_schedule_run(sessions, schedule, now, {"last_run_warning": held_warning(day)}):
    return RecurringRunOutcome(claimed=False)

  provisional_warning = SEND_NOT_CONFIRMED_WARNING if schedule.get("auto_send") and not suppress_auto_send else None
  # The token the record left on last_run_at once it landed: the schedule is this run's while it stays.
  recorded_at: datetime | None = None
  # The latest token this run has written, or sent, to last_run_at: the claim, the record's, the hold's.
  latest_token = now

  async def record_invoice(invoice_id: str) -> None:
    """Record the invoice on the schedule the moment it exists, before the send, and only while this run holds the claim.
    The record moves last_run_at on to a token of its own: kept at the claim token, a claim taken from that token by a run
    that read the schedule while this one held it still matched after the record and billed the period a second time
    (accounted#211).

    An error does not prove the record failed: it may have landed. So the run is first held, gated on the claim; of the
    record and the hold whichever commits first wins:
    - held: the record can no longer land, so RecurringRecordNotLandedError tells the service to remove the unnumbered
      draft; only once that is confirmed is the run given back (from the hold);
    - not held, or not known: the schedule is read back. Naming this run's invoice, it proves the record landed, and the
      run goes on to the send. Otherwise nobody can tell, the draft is kept and the run ends as RecurringInvoiceKeptError.
    A record that answers no row lost its claim to another run: it did not land and cannot, and the claim is not this
    run's to hold."""
    nonlocal recorded_at, latest_token
    record_ts = _later_than(now)
    latest_token = record_ts
    fields: dict[str, Any] = {
      **({"next_run_date": next_run_date} if next_run_date else {}),
      "last_run_at": record_ts,
      "last_invoice_id": invoice_id,
      # Until the send answers: if the run dies while sending, this is what the user reads.
      "last_run_warning": provisional_warning,
      "generated_count": schedule["generated_count"] + 1,
    }
    # The invoice just billed this period: point the schedule at the next one. The job's stale roll deliberately leaves it
    # alone (nothing was billed), so "Skapa faktura nu" still bills the missed period and advances it then.
    if schedule.get("period_start"):
      fields["period_start"] = advance_period_start(schedule["period_start"], schedule.get("interval_months") or 1)
    try:
      landed = await update_schedule(sessions, schedule, fields, gate={"last_run_at": now})
    except Exception as update_error:
      message = error_text(update_error)
      # A hold distinct from the claim and from the record's token, so the record (gated on the claim) can no longer land
      # once the hold has.
      hold_ts = _later_than(record_ts)
      latest_token = hold_ts
      hold = await hold_recurring_schedule_run(sessions, schedule, now, hold_ts, held_warning(day, _reason(update_error)))
      if hold == "held":
        raise RecurringRecordNotLandedError(invoice_id, f"schedule update failed for invoice {invoice_id}: {message}", hold_ts) from update_error
      if await schedule_records_invoice(sessions, schedule, invoice_id):
        log.warning(
          "recurring record answered an error but landed; the run goes on to the send", scheduleId=schedule_id, invoiceId=invoice_id, hold=hold, error=message
        )
        recorded_at = record_ts
        return
      raise RuntimeError(f"the record of invoice {invoice_id} on the schedule is not confirmed ({hold}): {message}") from update_error
    if not landed:
      raise RecurringRecordNotLandedError(invoice_id, "the schedule no longer holds this run: another run claimed it")
    recorded_at = record_ts

  try:
    async with sessions() as session:
      result = await recurring_schedule_service.execute_recurring_schedule(
        session, schedule, now, suppress_auto_send=suppress_auto_send, on_invoice_created=record_invoice
      )
  except RecurringInvoiceKeptError as err:
    log.error(
      "recurring run failed with its invoice in place, or possibly in place",
      error=repr(err),
      scheduleId=schedule_id,
      invoiceId=err.invoice_id,
      recorded=recorded_at is not None,
    )
    # Recorded: the schedule names the invoice and has moved on; the record's own warning stands. Not recorded: the
    # invoice may be there and the schedule does not know it, so it stays held and the person is told to look. The write
    # only ever sets a hold, so it needs no gate; like the hold it moves last_run_at on to a token of its own, so every
    # write gated on an earlier token (another run's record, closing warning or release) matches nothing and cannot erase
    # it (#206). Should it fail too, the held warning the claim or the hold wrote already says the same.
    if recorded_at is None:
      try:
        await update_schedule(sessions, schedule, {"last_run_at": _later_than(latest_token), "last_run_warning": held_warning(day, _reason(err))})
      except Exception as warning_error:
        log.error("the kept-invoice warning could not be written; the schedule stays held by its claim", error=repr(warning_error), scheduleId=schedule_id)
    raise
  except RecurringRecordNotLandedError as err:
    # Its draft is confirmed gone. Held: the run is given back from the hold. No hold (another run took the claim):
    # nothing here is this run's.
    if err.held_at is not None and not await release_recurring_schedule_run(
      sessions, schedule, err.held_at, {"last_run_warning": given_back_warning(_reason(err))}
    ):
      log.error("a held recurring run could not be given back; the schedule waits for a person", error=repr(err), scheduleId=schedule_id)
    raise
  except Exception as err:
    # Any other failure left no invoice: the claim is given back. A release that does not land leaves the schedule held by
    # its claim, for a person.
    if not await release_recurring_schedule_run(sessions, schedule, now, {"last_run_warning": given_back_warning(_reason(err))}):
      log.error("a failed recurring run could not give its claim back; the schedule waits for a person", error=repr(err), scheduleId=schedule_id)
    raise

  # The send has answered: its warning (or none) replaces the provisional one. Only while the schedule still holds this
  # run's record: a run that claimed it since wrote the held warning a person must read if it dies (accounted#213). Should
  # the write fail, the run is still recorded and the provisional warning asks the user to check the invoice.
  if result.warning != provisional_warning and recorded_at is not None:
    written, error = await write_unless_run_since(sessions, {**schedule, "last_run_at": recorded_at}, {"last_run_warning": result.warning})
    if error is not None:
      log.error("recurring run recorded but its warning could not be written", error=error, scheduleId=schedule_id, invoiceId=result.invoice_id)
    elif not written:
      log.info(
        "another run claimed the schedule after this run recorded its invoice; that run's warning stands",
        scheduleId=schedule_id,
        invoiceId=result.invoice_id,
      )

  return RecurringRunOutcome(claimed=True, result=result)
