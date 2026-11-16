"""Periodisering (accrual schedule) service (lib/bookkeeping/accruals/service.ts).

Ported early by bookkeeping.api.01: postDueInstallments and dissolveScheduleNow with their helpers (fetchLockDateFloor,
findNextOpenPeriodStart, dissolutionLines, completeScheduleIfDone). createAccrualSchedule and
cancelSchedulesForSource stay with bookkeeping.api.02.

Supabase calls whose error the TS ignored run in a savepoint (a refusal never fails the run); the installment claim
and the schedule completion keep the TS's compare-and-set filters.
"""

# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.bookkeeping.accruals_compute import day_after, first_of_month, max_iso_date
from api.bookkeeping.accruals_errors import AccrualNothingToDissolveError, AccrualScheduleNotActiveError, AccrualScheduleNotFoundError
from api.bookkeeping.rows import pg_error_message, pg_row
from api.common.dates import today_iso_utc
from api.dimensions import service as dimensions
from api.money import sum_ore

log = structlog.get_logger("bookkeeping.accruals")


@dataclass(slots=True)
class PostDueResult:
  posted: int = 0
  failed: int = 0
  skipped: int = 0
  errors: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class DissolveResult:
  journal_entry_id: str
  amount: Decimal


def post_due_result_json(result: PostDueResult) -> dict[str, Any]:
  """The PostDueResult object as the routes answer it."""
  return {"posted": result.posted, "failed": result.failed, "skipped": result.skipped, "errors": result.errors}


def _message(error: BaseException) -> str:
  if isinstance(error, DBAPIError):
    return pg_error_message(error)
  return str(error)


async def _quiet(session: AsyncSession, statement: Any, params: dict[str, Any]) -> Any:
  """A Supabase call whose result and error the TS left unread."""
  try:
    async with session.begin_nested():
      return await session.execute(statement, params)
  except DBAPIError:
    return None


async def _fetch_lock_date_floor(session: AsyncSession, company_id: UUID | str) -> str | None:
  result = await _quiet(
    session, text("SELECT to_char(bookkeeping_locked_through, 'YYYY-MM-DD') FROM company_settings WHERE company_id = :c"), {"c": str(company_id)}
  )
  locked_through = result.scalar_one_or_none() if result is not None else None
  return day_after(locked_through) if locked_through else None


async def _find_next_open_period_start(session: AsyncSession, company_id: UUID | str, date: str) -> tuple[str, str] | None:
  """(fiscal_period_id, period_start) of the earliest open period starting after `date`: a posting date inside a
  closed period (bokslut done) is clamped forward to it."""
  result = await _quiet(
    session,
    text("""
      SELECT id::text, to_char(period_start, 'YYYY-MM-DD') FROM fiscal_periods
       WHERE company_id = :c AND is_closed = false AND period_start > CAST(:d AS text)::date
       ORDER BY period_start ASC LIMIT 1
    """),
    {"c": str(company_id), "d": date},
  )
  row = result.one_or_none() if result is not None else None
  return (row[0], row[1]) if row is not None else None


def _dissolution_lines(schedule: dict[str, Any], amount: Any, line_description: str) -> list[dict[str, Any]]:
  """Expense: Dr target / Cr balance (17xx); revenue: Dr balance (29xx) / Cr target. Both lines carry the schedule's
  dimensions bag, so per-dimension views of the interim account net to zero."""
  if schedule["direction"] == "expense":
    lines = [
      {"account_number": schedule["target_account"], "debit_amount": amount, "credit_amount": 0, "line_description": line_description},
      {"account_number": schedule["balance_account"], "debit_amount": 0, "credit_amount": amount, "line_description": line_description},
    ]
  else:
    lines = [
      {"account_number": schedule["balance_account"], "debit_amount": amount, "credit_amount": 0, "line_description": line_description},
      {"account_number": schedule["target_account"], "debit_amount": 0, "credit_amount": amount, "line_description": line_description},
    ]
  bag = dimensions.coerce_dimensions_bag(schedule.get("dimensions"))
  if bag:
    for line in lines:
      line["dimensions"] = dict(bag)
  return lines


async def _complete_schedule_if_done(session: AsyncSession, company_id: UUID | str, schedule_id: str) -> None:
  result = await _quiet(
    session,
    text("SELECT count(*) FROM accrual_schedule_installments WHERE company_id = :c AND schedule_id = CAST(:s AS uuid) AND status = 'pending'"),
    {"c": str(company_id), "s": schedule_id},
  )
  if result is None or result.scalar_one() > 0:
    return
  await _quiet(
    session,
    text("UPDATE accrual_schedules SET status = 'completed' WHERE id = CAST(:s AS uuid) AND company_id = :c AND status = 'active'"),
    {"c": str(company_id), "s": schedule_id},
  )


async def post_due_installments(
  session: AsyncSession, company_id: UUID | str, *, user_id: UUID | str | None = None, schedule_id: str | None = None, today: str | None = None
) -> PostDueResult:
  """postDueInstallments: post every pending installment whose calendar month has begun, one verifikat each, CAS
  claimed pending→posted so a concurrent runner never double-books; one failure never blocks the rest. Cron runs fall
  back to each schedule's creator as the acting user."""
  today = today or today_iso_utc()
  result = PostDueResult()

  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text(
              """
              SELECT i.*, to_jsonb(s) AS schedule FROM accrual_schedule_installments i
                LEFT JOIN accrual_schedules s ON s.id = i.schedule_id
               WHERE i.company_id = :c AND i.status = 'pending' AND i.period_month <= CAST(:month AS text)::date
              """
              + (" AND i.schedule_id = CAST(:s AS uuid)" if schedule_id else "")
              + " ORDER BY i.period_month ASC"
            ),
            {"c": str(company_id), "month": first_of_month(today), **({"s": schedule_id} if schedule_id else {})},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to load due accrual installments: {pg_error_message(e)}") from e

  due = [pg_row(r) for r in rows]
  due = [i for i in due if (i.get("schedule") or {}).get("status") == "active"]
  if not due:
    return result

  lock_floor = await _fetch_lock_date_floor(session, company_id)
  touched: list[str] = []

  for installment in due:
    schedule = installment["schedule"]
    acting_user = str(user_id) if user_id is not None else schedule["user_id"]
    try:
      entry_date = max_iso_date(installment["period_month"], schedule.get("posting_floor_date"), lock_floor)
      fiscal_period_id = await engine.find_fiscal_period(session, company_id, entry_date)
      if not fiscal_period_id:
        # A date inside a CLOSED period (bokslut done while the lock date lags): clamp to the next open period.
        clamped = await _find_next_open_period_start(session, company_id, entry_date)
        if clamped is None:
          raise RuntimeError(f"Ingen öppen räkenskapsperiod för {entry_date} eller senare: skapa nästa räkenskapsår för att kunna bokföra periodiseringen")
        fiscal_period_id, entry_date = clamped

      month_label = installment["period_month"][:7]
      description = f"Periodisering {month_label}: {schedule['description']}" if schedule.get("description") else f"Periodisering {month_label}"
      entry = await engine.create_journal_entry(
        session,
        company_id,
        acting_user,
        {
          "fiscal_period_id": fiscal_period_id,
          "entry_date": entry_date,
          "description": description,
          "source_type": "accrual",
          "source_id": schedule["id"],
          "lines": _dissolution_lines(schedule, installment["amount"], description),
        },
      )

      # CAS claim: only the runner that flips pending→posted keeps its entry.
      try:
        async with session.begin_nested():
          claimed = (
            await session.execute(
              text("""
                UPDATE accrual_schedule_installments
                   SET status = 'posted', journal_entry_id = CAST(:je AS uuid), posted_at = :now, last_error = NULL
                 WHERE id = CAST(:id AS uuid) AND status = 'pending' RETURNING id
              """),
              {"je": entry["id"], "now": datetime.now(UTC), "id": installment["id"]},
            )
          ).all()
      except DBAPIError as claim_error:
        # The entry is committed but the installment did not flip: reverse our own entry, then record the failure.
        reversal_note = ""
        try:
          await engine.reverse_entry(session, company_id, acting_user, entry["id"])
        except Exception as reversal_error:
          log.error(
            "failed to reverse accrual entry after claim error",
            error=_message(reversal_error),
            companyId=str(company_id),
            installmentId=installment["id"],
            entryId=entry["id"],
          )
          reversal_note = f"; storno av verifikat {entry['id']} misslyckades också: {_message(reversal_error)}"
        raise RuntimeError(f"Failed to mark installment posted: {pg_error_message(claim_error)}{reversal_note}") from claim_error
      if not claimed:
        log.warning(
          "accrual installment claimed concurrently; reversing duplicate entry", companyId=str(company_id), installmentId=installment["id"], entryId=entry["id"]
        )
        await engine.reverse_entry(session, company_id, acting_user, entry["id"])
        result.skipped += 1
        continue

      if schedule["id"] not in touched:
        touched.append(schedule["id"])
      result.posted += 1
    except Exception as error:
      message = _message(error)
      log.error("failed to post accrual installment", error=message, companyId=str(company_id), installmentId=installment["id"], scheduleId=schedule["id"])
      result.failed += 1
      result.errors.append({"installmentId": installment["id"], "message": message})
      await _quiet(
        session,
        text("UPDATE accrual_schedule_installments SET last_error = :m WHERE id = CAST(:id AS uuid) AND status = 'pending'"),
        {"m": message, "id": installment["id"]},
      )

  for touched_id in touched:
    await _complete_schedule_if_done(session, company_id, touched_id)
  return result


async def dissolve_schedule_now(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, schedule_id: str, *, today: str | None = None
) -> DissolveResult:
  """dissolveScheduleNow: book what remains on a schedule in one verifikat dated today (clamped by the lock date and
  posting floor) and complete the schedule. Raises AccrualScheduleNotFoundError, AccrualScheduleNotActiveError or
  AccrualNothingToDissolveError."""
  today = today or today_iso_utc()
  result = await _quiet(
    session,
    text("SELECT * FROM accrual_schedules WHERE company_id = :c AND id = CAST(CAST(:s AS text) AS uuid)"),
    {"c": str(company_id), "s": schedule_id},
  )
  row = result.mappings().one_or_none() if result is not None else None
  if row is None:
    raise AccrualScheduleNotFoundError()
  schedule = pg_row(row)
  if schedule["status"] != "active":
    raise AccrualScheduleNotActiveError(schedule["status"])

  try:
    async with session.begin_nested():
      pending = [
        pg_row(r)
        for r in (
          await session.execute(
            text("SELECT * FROM accrual_schedule_installments WHERE company_id = :c AND schedule_id = CAST(:s AS uuid) AND status = 'pending'"),
            {"c": str(company_id), "s": schedule["id"]},
          )
        )
        .mappings()
        .all()
      ]
  except DBAPIError as e:
    raise RuntimeError(f"Failed to load installments: {pg_error_message(e)}") from e
  if not pending:
    await _complete_schedule_if_done(session, company_id, schedule["id"])
    raise AccrualNothingToDissolveError()

  amount = sum_ore(i["amount"] for i in pending)
  lock_floor = await _fetch_lock_date_floor(session, company_id)
  entry_date = max_iso_date(today, schedule.get("posting_floor_date"), lock_floor)
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, entry_date)
  if not fiscal_period_id:
    raise RuntimeError(f"Ingen öppen räkenskapsperiod för {entry_date}")

  description = f"Periodisering, slutupplösning: {schedule['description']}" if schedule.get("description") else "Periodisering, slutupplösning"
  entry = await engine.create_journal_entry(
    session,
    company_id,
    user_id,
    {
      "fiscal_period_id": fiscal_period_id,
      "entry_date": entry_date,
      "description": description,
      "source_type": "accrual",
      "source_id": schedule["id"],
      "lines": _dissolution_lines(schedule, amount, description),
    },
  )

  pending_ids = [i["id"] for i in pending]
  try:
    async with session.begin_nested():
      claimed = (
        await session.execute(
          text("""
            UPDATE accrual_schedule_installments
               SET status = 'posted', journal_entry_id = CAST(:je AS uuid), posted_at = :now, last_error = NULL
             WHERE id::text IN :ids AND status = 'pending' RETURNING id
          """).bindparams(bindparam("ids", expanding=True)),
          {"je": entry["id"], "now": datetime.now(UTC), "ids": pending_ids},
        )
      ).all()
  except DBAPIError:
    claimed = None
  if claimed is None or len(claimed) != len(pending_ids):
    # The set changed under us: undo the combined entry and let the caller retry against the new state.
    try:
      await engine.reverse_entry(session, company_id, user_id, entry["id"])
    except Exception as reversal_error:
      message = _message(reversal_error)
      log.error(
        "failed to reverse combined dissolution entry after lost claim race",
        error=message,
        companyId=str(company_id),
        scheduleId=schedule_id,
        entryId=entry["id"],
      )
      await _quiet(
        session,
        text("UPDATE accrual_schedule_installments SET last_error = :m WHERE id::text IN :ids AND company_id = :c").bindparams(
          bindparam("ids", expanding=True)
        ),
        {
          "m": f"Storno av samlad upplösning (verifikat {entry['id']}) misslyckades: kontrollera interimskontot: {message}"[:2000],
          "ids": pending_ids,
          "c": str(company_id),
        },
      )
      raise RuntimeError(f"Periodiseringen ändrades samtidigt och vändningen av det samlade verifikatet misslyckades: {message}") from reversal_error
    raise RuntimeError("Periodiseringen ändrades samtidigt: försök igen")

  await _quiet(
    session,
    text("UPDATE accrual_schedules SET status = 'completed' WHERE id = CAST(:s AS uuid) AND company_id = :c AND status = 'active'"),
    {"c": str(company_id), "s": schedule["id"]},
  )
  return DissolveResult(journal_entry_id=entry["id"], amount=amount)
