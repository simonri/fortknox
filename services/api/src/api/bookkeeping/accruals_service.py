"""Periodisering (accrual schedule) service (lib/bookkeeping/accruals/service.ts).

A schedule spreads one invoice line's net amount over the calendar months of a service period. The origin entry books
the net to an interim account (17xx/29xx); this service posts the monthly dissolutions:

  expense:  Dr target (5xxx/6xxx) / Cr balance (17xx förutbetald, 29xx upplupen kostnad)
  revenue:  Dr balance (29xx förutbetald, 17xx upplupen intäkt) / Cr target (3xxx)

A month reaches the books at most once, whichever door posts it: its verifikat and its own row (pending to posted) are
committed in one transaction, a single month through engine.commit_accrual_installment (post_due_installments: the
cron, Bokför förfallna, the catch-up), the rest of a schedule through engine.commit_accrual_dissolution
(dissolve_schedule_now), which marks exactly the months its amount was added up from. A run that finds its month, or its
set of months, taken or changed cancels its draft, which has no voucher number, so overlapping runs post one verifikat
and no storno. The TS's fallback for a database without the two functions is not ported: they are engine code here.

A deferral posts on max(release date, posting_floor_date, company lock date + 1), so catch-up months book correctly and
the interim account never goes negative. An upplupen kostnad (expense on 29xx) or upplupen intäkt (revenue on 17xx)
covers months before the invoice and posts on the last day of each month, never moved by the floor or a lock.

Every input goes to the engine through api.bookkeeping.posting_port, which passes it on unchanged and, while
POSTING_EVENTS is shadow or strict, also records a business event per verifikat.

Supabase calls whose error the TS ignored run in a savepoint (a refusal never fails the run).
"""

# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback

import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from typing import Any, cast
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, journal_rpc, posting_port
from api.bookkeeping.accruals_accounts import is_accrued_cost_account, is_accrued_income_account
from api.bookkeeping.accruals_business_events import accrual_dissolution_business_event, accrual_storno_business_event
from api.bookkeeping.accruals_compute import (
  compute_installments,
  day_after,
  deferral_release_date,
  first_of_month,
  last_of_month,
  list_calendar_months,
  max_iso_date,
  replan_pending_installments,
)
from api.bookkeeping.accruals_errors import (
  AccrualNothingToDissolveError,
  AccrualReplanInvalidError,
  AccrualScheduleNotActiveError,
  AccrualScheduleNotFoundError,
)
from api.bookkeeping.correction_chain import live_entry_of
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.bookkeeping.service import CannotReverseNonPostedError, EntryAlreadyReversedError
from api.common.dates import today_iso_stockholm
from api.common.db import DBContext, current_db_context, set_session_context
from api.common.shared_types import AccrualReplanMonth, AccrualReplanResult
from api.dimensions import service as dimensions
from api.money import js_math_round, round_ore, sum_ore, to_double

log = structlog.get_logger("bookkeeping.accruals")


@dataclass(slots=True)
class PostDueResult:
  posted: int = 0
  failed: int = 0
  skipped: int = 0
  errors: list[dict[str, str]] = field(default_factory=list)
  # Due months not started because the caller's deadline came first; the next run posts them.
  deferred: int | None = None


@dataclass(frozen=True, slots=True)
class DissolveResult:
  journal_entry_id: str
  amount: Decimal


def is_accrued_schedule(schedule: Mapping[str, Any]) -> bool:
  """An upplupen kostnad (29xx on an expense) or intäkt (17xx on revenue), not a deferral."""
  return (
    is_accrued_cost_account(schedule.get("balance_account"))
    if schedule.get("direction") == "expense"
    else is_accrued_income_account(schedule.get("balance_account"))
  )


def installment_due_date(schedule: Mapping[str, Any], period_month: str) -> str:
  """installmentDueDate (ported early by bookkeeping.delta.02, the accrual list's due count): the day a month of
  `schedule` falls due, its release day for a deferral and its month's first day for an upplupen kostnad or intäkt."""
  return first_of_month(period_month) if is_accrued_schedule(schedule) else deferral_release_date(period_month, schedule.get("release_day"))


def installment_entry_date(schedule: Mapping[str, Any], period_month: str, lock_floor: str | None) -> str:
  """installmentEntryDate: the day a month of `schedule` posts on, before a closed fiscal year moves a deferral on: an
  upplupen kostnad or intäkt on its own month's last day, a deferral on its release day, never before the posting floor
  or the lock date. One rule for the postings and for what a staged proposal says its approval changes."""
  if is_accrued_schedule(schedule):
    return last_of_month(period_month)
  return max_iso_date(deferral_release_date(period_month, schedule.get("release_day")), schedule.get("posting_floor_date"), lock_floor)


def post_due_result_json(result: PostDueResult) -> dict[str, Any]:
  """The PostDueResult object as the routes answer it."""
  out: dict[str, Any] = {"posted": result.posted, "failed": result.failed, "skipped": result.skipped, "errors": result.errors}
  if result.deferred is not None:
    out["deferred"] = result.deferred
  return out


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


async def _deferral_posting(
  session: AsyncSession, company_id: UUID | str, period_month: str, schedule: Mapping[str, Any], lock_floor: str | None
) -> tuple[str, str]:
  """deferralPosting: (entry date, fiscal period) of a deferral's month, never before the origin entry put the amount on
  the interim account, and a closed year clamps to the next open one."""
  entry_date = installment_entry_date(schedule, period_month, lock_floor)
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, entry_date)
  if fiscal_period_id:
    return entry_date, fiscal_period_id
  # A date inside a CLOSED period (bokslut done while the lock date lags): clamp to the next open period instead of
  # retrying the same impossible date forever.
  clamped = await _find_next_open_period_start(session, company_id, entry_date)
  if clamped is None:
    raise RuntimeError(f"Ingen öppen räkenskapsperiod för {entry_date} eller senare: skapa nästa räkenskapsår för att kunna bokföra periodiseringen")
  return clamped[1], clamped[0]


async def _accrued_posting(session: AsyncSession, company_id: UUID | str, period_month: str, direction: str, lock_floor: str | None) -> tuple[str, str]:
  """accruedPosting: an upplupen kostnad or intäkt books on the last day of its own month, before the invoice that
  clears the interim account, so neither the posting floor nor a clamp applies. A month that cannot take the entry fails
  here (it stays pending with last_error) instead of landing in another month. Booking refuses such months up front;
  this only fires when a period was locked or closed in between."""
  entry_date = last_of_month(period_month)
  subject = "Den upplupna kostnaden" if direction == "expense" else "Den upplupna intäkten"
  if lock_floor and entry_date < lock_floor:
    raise RuntimeError(
      f"{subject} för {period_month[:7]} ska bokföras {entry_date}, men datumet ligger inom företagets låsdatum. "
      + "Den flyttas inte till en annan månad: flytta låsdatumet och välj Bokför förfallna, eller kreditera fakturan."
    )
  fiscal_period_id = await engine.find_fiscal_period(session, company_id, entry_date)
  if not fiscal_period_id:
    raise RuntimeError(
      f"{subject} för {period_month[:7]} ska bokföras {entry_date}, men inget öppet räkenskapsår täcker datumet. "
      + "Den flyttas inte till en annan period: lägg upp räkenskapsåret om det saknas och välj Bokför förfallna, annars kreditera fakturan."
    )
  return entry_date, fiscal_period_id


def _dissolution_lines(schedule: dict[str, Any], amount: Any, line_description: str) -> list[dict[str, Any]]:
  """Expense: Dr target / Cr balance; revenue: Dr balance / Cr target. Both lines carry the schedule's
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


def now_ms() -> float:
  """Date.now(): the clock the posting run's deadline is read against."""
  return time.time() * 1000


# An accrual draft is committed (or cancelled) within the call that made it, so one that is still a draft half an
# hour later was left by a run that was killed between the two. It has no voucher number and no door will post it; it
# is cancelled so it does not sit in the drafts list looking like a month someone should book by hand.
ABANDONED_DRAFT_MIN_AGE_MS = 30 * 60 * 1000
# How long a draft whose cancel keeps failing is tried again (once a day), and then left alone.
ABANDONED_DRAFT_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000
# A problem with a draft is reported only while the draft is younger than this: the windows [30 min, 24.5 h) of two
# daily runs 24 hours apart do not overlap, so the one daily run whose window a draft falls in reports it and the runs
# after it are quiet. Nothing can be written on a draft behind a lock, so its age is the only memory there is.
ABANDONED_DRAFT_REPORT_AGE_MS = 24.5 * 60 * 60 * 1000
ABANDONED_DRAFT_BATCH = 200

_ABANDONED_DRAFTS = """
  SELECT je.id, je.company_id, je.user_id, je.created_at, fp.is_closed, fp.locked_at
    FROM journal_entries je
    JOIN fiscal_periods fp ON fp.id = je.fiscal_period_id
   WHERE je.source_type = 'accrual' AND je.status = 'draft'
     AND je.created_at >= :since AND je.created_at < :older_than
"""


@dataclass(frozen=True, slots=True)
class AbandonedDraftsResult:
  cancelled: int = 0
  failed: int = 0
  locked: int = 0


async def cancel_abandoned_accrual_drafts(session: AsyncSession, *, now: datetime | None = None) -> AbandonedDraftsResult:
  """cancelAbandonedAccrualDrafts (ported early by bookkeeping.delta.02, the cron's sweep): cancel the accrual drafts
  killed runs left behind, in every company, whether or not a month is due today; the daily cron calls this once per
  run. Only this service drafts with source_type 'accrual', so the query is the whole set: drafts between half an hour
  and a week old in a fiscal year that is open, oldest first, at most ABANDONED_DRAFT_BATCH, the year's lock filtered
  in the query so drafts that cannot be cancelled never take the place of ones that can.

  A draft whose year was closed or locked after the killed run drafted it cannot be cancelled (enforce_period_lock
  refuses the write) and cannot be posted either: it is never tried; the daily run whose window it falls in reports it
  once as an error. A cancel that fails for another reason is reported once the same way and tried again quietly each
  day for a week. Each cancel runs as its company (set_session_context) in its own savepoint."""
  now_ts = (now or datetime.now(UTC)).timestamp() * 1000
  older_than = datetime.fromtimestamp((now_ts - ABANDONED_DRAFT_MIN_AGE_MS) / 1000, UTC)

  def reportable(row: dict[str, Any]) -> bool:
    return now_ts - row["created_at"].timestamp() * 1000 < ABANDONED_DRAFT_REPORT_AGE_MS

  try:
    async with session.begin_nested():
      drafts = (
        (
          await session.execute(
            text(_ABANDONED_DRAFTS + " AND fp.is_closed = false AND fp.locked_at IS NULL ORDER BY je.created_at ASC LIMIT :n"),
            {"since": datetime.fromtimestamp((now_ts - ABANDONED_DRAFT_MAX_AGE_MS) / 1000, UTC), "older_than": older_than, "n": ABANDONED_DRAFT_BATCH},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to look for abandoned accrual drafts: {pg_error_message(e)}") from e

  cancelled = 0
  failed = 0
  for draft in drafts:
    company_id, draft_id = str(draft["company_id"]), str(draft["id"])
    try:
      await set_session_context(session, DBContext(company_id=UUID(company_id), actor_type="cron"))
      async with session.begin_nested():
        await engine.cancel_draft_entry(session, company_id, str(draft["user_id"]), draft_id)
      cancelled += 1
      log.info("cancelled an accrual draft a killed run left behind", companyId=company_id, draftId=draft_id)
    except Exception as cancel_error:
      failed += 1
      context = {"companyId": company_id, "draftId": draft_id, "createdAt": draft["created_at"].isoformat()}
      if reportable(dict(draft)):
        log.error(
          "an abandoned accrual draft could not be cancelled; it has no voucher number and is tried again daily for a week",
          error=_message(cancel_error),
          **context,
        )
      else:
        log.info("abandoned accrual draft still not cancelled", message=_message(cancel_error), **context)

  # The drafts the query above leaves out because their year is closed or locked: reported once, by the run whose
  # window they fall in.
  try:
    async with session.begin_nested():
      recent = (
        (
          await session.execute(
            text(_ABANDONED_DRAFTS + " ORDER BY je.created_at ASC LIMIT :n"),
            {"since": datetime.fromtimestamp((now_ts - ABANDONED_DRAFT_REPORT_AGE_MS) / 1000, UTC), "older_than": older_than, "n": ABANDONED_DRAFT_BATCH},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to look for abandoned accrual drafts in closed years: {pg_error_message(e)}") from e
  locked = 0
  for draft in recent:
    if not draft["is_closed"] and not draft["locked_at"]:
      continue
    locked += 1
    log.error(
      "an abandoned accrual draft sits in a closed or locked fiscal year: it cannot be cancelled or posted and is left as an unnumbered draft",
      error="abandoned accrual draft behind a period lock",
      companyId=str(draft["company_id"]),
      draftId=str(draft["id"]),
      createdAt=draft["created_at"].isoformat(),
    )
  return AbandonedDraftsResult(cancelled=cancelled, failed=failed, locked=locked)


_MANUAL_ORIGIN_REVERSED_MESSAGE = (
  "Verifikatet som periodiseringen utgår från är makulerat utan rättelse, så månaden bokförs inte. "
  + "Ångra periodiseringen, och lägg vid behov upp en ny från det verifikat som står kvar."
)


async def _manual_origin_stands(session: AsyncSession, company_id: UUID | str, schedule: Mapping[str, Any], cache: dict[str, bool]) -> bool:
  """Whether a manual periodisering's origin verifikat still stands: posted, or stornoed with a posted rättelse in its
  place. Reversing the origin cancels its manual plans; this keeps a month from posting when that did not run. Invoice
  plans and plans from an ingående balans have no origin to check. Cached per run."""
  origin_id = schedule.get("origin_journal_entry_id") if schedule.get("source_kind") == "manual" else None
  if not origin_id:
    return True
  if origin_id not in cache:
    live = await live_entry_of(session, company_id, origin_id)
    cache[origin_id] = live.id is not None or live.exhausted
  return cache[origin_id]


def _dissolution_event(schedule: Mapping[str, Any], occurred_on: str, amount: Any) -> dict[str, Any]:
  return accrual_dissolution_business_event(schedule=schedule, occurred_on=occurred_on, amount=amount, link_basis=dict(link_basis_columns("user_created")))


async def post_due_installments(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  user_id: UUID | str | None = None,
  schedule_id: str | None = None,
  today: str | None = None,
  deadline: float | None = None,
) -> PostDueResult:
  """postDueInstallments: post every pending installment that has fallen due on the Stockholm day (installment_due_date:
  a deferral's month waits for its release day), one verifikat each, committed together with the month's row so a
  concurrent runner never double-books; one failure never blocks the rest. Cron runs fall back to each schedule's creator
  as the acting user. `deadline` (epoch ms, the cron's time budget) stops it starting further months: those stay
  pending, counted in `deferred`."""
  today = today or today_iso_stockholm()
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
  # The query takes every month that has begun; a month whose release day is still ahead waits for it.
  due = [i for i in due if (i.get("schedule") or {}).get("status") == "active" and installment_due_date(i["schedule"], str(i["period_month"])) <= today]
  if not due:
    return result

  lock_floor = await _fetch_lock_date_floor(session, company_id)
  touched: list[str] = []
  origin_standing: dict[str, bool] = {}

  for index, installment in enumerate(due):
    # A month not started stays pending, untouched: the next run takes it.
    if deadline is not None and now_ms() >= deadline:
      result.deferred = len(due) - index
      break
    schedule = installment["schedule"]
    acting_user = str(user_id) if user_id is not None else schedule["user_id"]
    try:
      if not await _manual_origin_stands(session, company_id, schedule, origin_standing):
        raise RuntimeError(_MANUAL_ORIGIN_REVERSED_MESSAGE)
      entry_date, fiscal_period_id = (
        await _accrued_posting(session, company_id, installment["period_month"], schedule["direction"], lock_floor)
        if is_accrued_schedule(schedule)
        else await _deferral_posting(session, company_id, installment["period_month"], schedule, lock_floor)
      )

      month_label = installment["period_month"][:7]
      description = f"Periodisering {month_label}: {schedule['description']}" if schedule.get("description") else f"Periodisering {month_label}"
      # Draft first: it holds no voucher number, so a month another run takes in the meantime costs a cancelled draft and
      # nothing else.
      # The event is dated the month the share belongs to: its last day for an upplupen kostnad or intäkt (its entry date,
      # never moved), its first for a deferral.
      draft = await posting_port.draft_journal_entry(
        session,
        company_id,
        acting_user,
        event=partial(_dissolution_event, schedule, entry_date if is_accrued_schedule(schedule) else installment["period_month"], installment["amount"]),
        input_={
          "fiscal_period_id": fiscal_period_id,
          "entry_date": entry_date,
          "description": description,
          "source_type": "accrual",
          "source_id": schedule["id"],
          "lines": _dissolution_lines(schedule, installment["amount"], description),
        },
      )

      # The voucher number and the month's pending to posted in one transaction, under the month's row lock.
      committed = await posting_port.commit_sql_posting(session, company_id, acting_user, fn="commit_accrual_installment", args=[draft, installment["id"]])
      if committed["outcome"] == "not_pending":
        log.info(
          "accrual installment already taken by another run; draft cancelled, nothing posted",
          companyId=str(company_id),
          installmentId=installment["id"],
          draftId=draft["id"],
        )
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
  posting floor) and complete the schedule. For an upplupen kostnad or intäkt whose month can no longer take its entry
  this is the explicit way out: the confirm dialog says the remainder books today. Raises AccrualScheduleNotFoundError, AccrualScheduleNotActiveError or
  AccrualNothingToDissolveError."""
  today = today or today_iso_stockholm()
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
  draft = await posting_port.draft_journal_entry(
    session,
    company_id,
    user_id,
    # The rest dissolved by decision today.
    event=partial(_dissolution_event, schedule, today, amount),
    input_={
      "fiscal_period_id": fiscal_period_id,
      "entry_date": entry_date,
      "description": description,
      "source_type": "accrual",
      "source_id": schedule["id"],
      "lines": _dissolution_lines(schedule, amount, description),
    },
  )

  # The voucher number, every pending month and the schedule's completion in one transaction, for exactly the months the
  # amount was added up from.
  link = {"scheduleId": schedule["id"], "installmentIds": [i["id"] for i in pending]}
  committed = await posting_port.commit_sql_posting(session, company_id, user_id, fn="commit_accrual_dissolution", args=[draft, link])
  if committed["outcome"] == "not_pending":
    # The posting run booked a month, a credit cancelled them or a re-plan replaced them since they were read. Nothing
    # was posted: the draft had no number and is cancelled, and no month was touched.
    raise RuntimeError("Periodiseringen ändrades samtidigt: försök igen")
  return DissolveResult(journal_entry_id=committed["entry"]["id"], amount=amount)


# ── createAccrualSchedule / cancelSchedulesForSource (bookkeeping.api.02) ─────────────────────────────────────


@dataclass(frozen=True, slots=True)
class AccrualScheduleSpec:
  """AccrualScheduleSpec: one deferred invoice line, or a manual plan. `balance_account` is the interim account (17xx or
  29xx, in either direction), `target_account` the P&L account the amount dissolves to, `dimensions` the bag as booked
  on the origin entry's interim line."""

  direction: str
  balance_account: str
  target_account: str
  total_amount_sek: Any
  period_start: str
  period_end: str
  description: str | None = None
  supplier_invoice_id: str | None = None
  supplier_invoice_item_id: str | None = None
  invoice_id: str | None = None
  invoice_item_id: str | None = None
  dimensions: dict[str, str] | None = None
  source_kind: str = "invoice"


async def create_accrual_schedule(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  spec: AccrualScheduleSpec,
  *,
  posting_floor_date: str,
  origin_journal_entry_id: str | None = None,
  post_catch_up: bool = True,
  today: str | None = None,
) -> dict[str, Any]:
  """createAccrualSchedule: the schedule and its monthly installments for one deferred invoice line, then (unless
  post_catch_up is False) every installment whose month has already begun is posted. Catch-up failures do not raise:
  they are recorded on the installment and retried by the daily cron."""
  plan = compute_installments(spec.total_amount_sek, spec.period_start, spec.period_end)
  try:
    async with session.begin_nested():
      schedule = (
        (
          await session.execute(
            text("""
              INSERT INTO accrual_schedules
                (user_id, company_id, direction, source_kind, supplier_invoice_id, supplier_invoice_item_id, invoice_id, invoice_item_id, balance_account,
                 target_account, total_amount, period_start, period_end, months, origin_journal_entry_id, posting_floor_date, status,
                 description, dimensions)
              VALUES (:u, :c, :direction, :source_kind, CAST(:si AS uuid), CAST(:sii AS uuid), CAST(:inv AS uuid), CAST(:ii AS uuid), :balance, :target, :total,
                      CAST(CAST(:start AS text) AS date), CAST(CAST(:end AS text) AS date), :months, CAST(:origin AS uuid),
                      CAST(CAST(:floor AS text) AS date), 'active', :description, CAST(:dims AS jsonb))
              RETURNING *
            """),
            {
              "u": str(user_id),
              "c": str(company_id),
              "direction": spec.direction,
              "source_kind": spec.source_kind,
              "si": spec.supplier_invoice_id,
              "sii": spec.supplier_invoice_item_id,
              "inv": spec.invoice_id,
              "ii": spec.invoice_item_id,
              "balance": spec.balance_account,
              "target": spec.target_account,
              "total": round_ore(spec.total_amount_sek),
              "start": spec.period_start,
              "end": spec.period_end,
              "months": len(plan),
              "origin": origin_journal_entry_id,
              "floor": posting_floor_date,
              "description": spec.description,
              "dims": json.dumps(spec.dimensions or {}),
            },
          )
        )
        .mappings()
        .one()
      )
  except DBAPIError as e:
    raise RuntimeError(f"Failed to create accrual schedule: {pg_error_message(e)}") from e
  schedule_row = pg_row(schedule)

  try:
    async with session.begin_nested():
      for installment in plan:
        await session.execute(
          text("""
            INSERT INTO accrual_schedule_installments (user_id, company_id, schedule_id, period_month, amount, status)
            VALUES (:u, :c, CAST(:s AS uuid), CAST(CAST(:m AS text) AS date), :a, 'pending')
          """),
          {"u": str(user_id), "c": str(company_id), "s": schedule_row["id"], "m": installment.period_month, "a": installment.amount},
        )
  except DBAPIError as e:
    # A schedule without installments is inert but confusing: clean it up.
    await _quiet(session, text("DELETE FROM accrual_schedules WHERE id = CAST(:id AS uuid)"), {"id": schedule_row["id"]})
    raise RuntimeError(f"Failed to create accrual installments: {pg_error_message(e)}") from e

  if post_catch_up:
    result = await post_due_installments(session, company_id, user_id=user_id, schedule_id=schedule_row["id"], today=today)
    if result.failed > 0:
      log.warning("accrual catch-up posting failed for some installments", companyId=str(company_id), scheduleId=schedule_row["id"], failed=result.failed)
  return schedule_row


# ── replanRemainingInstallments (bookkeeping.delta.18) ────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _PlannedReplan:
  result: AccrualReplanResult
  plan: list[dict[str, Any]]


async def _plan_replan(ctx: OperationContext, schedule_id: str, change: Mapping[str, Any]) -> _PlannedReplan:
  params = {"c": str(ctx.company_id), "s": schedule_id}
  try:
    async with ctx.session.begin_nested():
      row = (
        (await ctx.session.execute(text("SELECT * FROM accrual_schedules WHERE company_id = :c AND id = CAST(CAST(:s AS text) AS uuid)"), params))
        .mappings()
        .one_or_none()
      )
      installments = [
        {"period_month": r.period_month.isoformat(), "amount": r.amount, "status": r.status}
        for r in await ctx.session.execute(
          text("""
            SELECT period_month, amount, status FROM accrual_schedule_installments
             WHERE company_id = :c AND schedule_id = CAST(CAST(:s AS text) AS uuid) ORDER BY period_month
          """),
          params,
        )
      ]
  except DBAPIError as e:
    raise RuntimeError(f"Failed to load accrual schedule: {pg_error_message(e)}") from e
  if row is None:
    raise AccrualScheduleNotFoundError()
  schedule = pg_row(row)
  if schedule["status"] != "active":
    raise AccrualScheduleNotActiveError(schedule["status"])
  if is_accrued_schedule(schedule):
    raise AccrualReplanInvalidError("accrued_cost" if schedule["direction"] == "expense" else "accrued_income")

  # A credit cancels the pending months before it stornoes the posted ones; a schedule left active with cancelled months
  # is a credit still settling.
  if any(i["status"] == "cancelled" for i in installments):
    raise AccrualReplanInvalidError("cancelled_months")
  pending = [i for i in installments if i["status"] == "pending"]
  posted = [i for i in installments if i["status"] == "posted"]
  if not pending:
    raise AccrualReplanInvalidError("nothing_pending")

  given_end = change.get("period_end")
  period_end: str = given_end if given_end is not None else schedule["period_end"]
  release_day_before: int | None = schedule.get("release_day")
  release_day: int | None = change.get("release_day", release_day_before)
  if period_end < schedule["period_start"]:
    raise AccrualReplanInvalidError("end_before_start")
  if period_end == schedule["period_end"] and release_day == release_day_before:
    raise AccrualReplanInvalidError("no_change")
  last_month = first_of_month(period_end)
  if any(i["period_month"] > last_month for i in posted):
    raise AccrualReplanInvalidError("end_before_posted")

  remaining = round_ore(to_double(schedule["total_amount"]) - to_double(sum_ore(i["amount"] for i in posted)))
  posted_months = {i["period_month"] for i in posted}
  open_months = [m for m in list_calendar_months(schedule["period_start"], period_end) if m not in posted_months]
  if not open_months:
    raise AccrualReplanInvalidError("no_month_left")
  if js_math_round(to_double(remaining) * 100) < len(open_months):
    raise AccrualReplanInvalidError("amount_too_small")

  plan = [
    {"period_month": i.period_month, "amount": i.amount}
    for i in replan_pending_installments(total_amount=schedule["total_amount"], period_start=schedule["period_start"], period_end=period_end, posted=posted)
  ]
  lock_floor = await _fetch_lock_date_floor(ctx.session, ctx.company_id)

  def months(rows: Sequence[Mapping[str, Any]], day: int | None) -> list[AccrualReplanMonth]:
    booked_on = {**schedule, "release_day": day}
    return [
      {"period_month": r["period_month"], "amount": r["amount"], "booking_date": installment_entry_date(booked_on, r["period_month"], lock_floor)} for r in rows
    ]

  return _PlannedReplan(
    plan=plan,
    result={
      "accrual_schedule_id": schedule["id"],
      "period_start": schedule["period_start"],
      "period_end_before": schedule["period_end"],
      "period_end_after": period_end,
      "release_day_before": release_day_before,
      "release_day_after": release_day,
      "remaining_amount": remaining,
      "before": months(pending, release_day_before),
      "after": months(plan, release_day),
    },
  )


async def replan_accrual_installments(
  session: AsyncSession,
  company_id: UUID | str,
  schedule_id: str,
  user_id: UUID | str,
  period_end: str,
  release_day: int | None,
  installments: Sequence[Mapping[str, Any]],
) -> dict[str, int]:
  """The replan_accrual_installments RPC (disposition python_service): replace a schedule's pending months with
  `installments` ({period_month, amount}) and set its new end and release day, after checking under the schedule's row
  lock that the posted and the new months cover the period exactly once and add up to the total. A refusal is an RpcError
  with the RPC's own text. Runs in the caller's transaction; the caller wraps it in a savepoint."""
  ctx = current_db_context(session)
  if ctx is not None and ctx.user_id is not None and str(ctx.user_id) != str(user_id):
    raise journal_rpc.RpcError("unauthorized: user attribution does not match caller", "42501")
  params = {"c": str(company_id), "s": schedule_id}
  role = (
    await session.execute(
      text("""
        SELECT cm.role::text FROM company_members cm JOIN companies co ON co.id = cm.company_id AND co.archived_at IS NULL
         WHERE cm.company_id = :c AND cm.user_id = :u
      """),
      {"c": str(company_id), "u": str(user_id)},
    )
  ).scalar_one_or_none()
  if role not in ("owner", "admin", "member"):
    raise journal_rpc.RpcError(f"unauthorized: caller cannot write to company {company_id}", "42501")

  # The schedule row serialises re-plans of one schedule.
  schedule = (
    (
      await session.execute(
        text("SELECT * FROM accrual_schedules WHERE id = CAST(CAST(:s AS text) AS uuid) AND company_id = :c FOR UPDATE"),
        params,
      )
    )
    .mappings()
    .one_or_none()
  )
  if schedule is None:
    raise journal_rpc.RpcError("ACCRUAL_SCHEDULE_NOT_FOUND")
  if schedule["status"] != "active":
    raise journal_rpc.RpcError(f"ACCRUAL_SCHEDULE_NOT_ACTIVE: {schedule['status']}")
  period_start = schedule["period_start"].isoformat()
  if period_end < period_start:
    raise journal_rpc.RpcError("ACCRUAL_REPLAN_INVALID: the period end precedes the period start")
  if not installments:
    raise journal_rpc.RpcError("ACCRUAL_REPLAN_INVALID: no months to plan")

  kept = (
    await session.execute(
      text("SELECT period_month, amount, status FROM accrual_schedule_installments WHERE schedule_id = CAST(CAST(:s AS text) AS uuid) AND status <> 'pending'"),
      params,
    )
  ).all()
  # A credit cancels the pending months before it stornoes the posted ones: cancelled months on an active schedule are a
  # credit still settling.
  if any(r.status == "cancelled" for r in kept):
    raise journal_rpc.RpcError("ACCRUAL_REPLAN_CONFLICT: the schedule has cancelled months")

  # Posted and new months together: every month of the period exactly once, adding up to the schedule's total.
  months = list_calendar_months(period_start, period_end)
  covered = [i["period_month"] for i in installments] + [r.period_month.isoformat() for r in kept if r.status == "posted"]
  total = sum((Decimal(str(i["amount"])) for i in installments), Decimal(0)) + sum((r.amount for r in kept if r.status == "posted"), Decimal(0))
  if sorted(covered) != months or total != schedule["total_amount"]:
    raise journal_rpc.RpcError("ACCRUAL_REPLAN_CONFLICT: the months no longer cover the period once or add up to the total")

  await session.execute(
    text("""
      DELETE FROM accrual_schedule_installments
       WHERE schedule_id = CAST(CAST(:s AS text) AS uuid) AND company_id = :c AND status = 'pending' AND journal_entry_id IS NULL
    """),
    params,
  )
  await session.execute(
    text("""
      INSERT INTO accrual_schedule_installments (user_id, company_id, schedule_id, period_month, amount, status)
      VALUES (:u, :c, CAST(CAST(:s AS text) AS uuid), CAST(CAST(:m AS text) AS date), :a, 'pending')
    """),
    [{**params, "u": schedule["user_id"], "m": i["period_month"], "a": i["amount"]} for i in installments],
  )
  await session.execute(
    text("""
      UPDATE accrual_schedules SET period_end = CAST(CAST(:end AS text) AS date), months = :n, release_day = :day
       WHERE id = CAST(CAST(:s AS text) AS uuid) AND company_id = :c
    """),
    {**params, "end": period_end, "n": len(months), "day": release_day},
  )
  return {"months": len(months), "pending_months": len(installments)}


def _replan_failure(ctx: OperationContext, schedule_id: str, error: Exception) -> OperationOutcome:
  message = _message(error)
  if "ACCRUAL_SCHEDULE_NOT_FOUND" in message:
    return OperationOutcome(ok=False, code="ACCRUAL_NOT_FOUND")
  if "ACCRUAL_SCHEDULE_NOT_ACTIVE" in message:
    return OperationOutcome(ok=False, code="ACCRUAL_NOT_ACTIVE")
  # The posting run booked a month, or another re-plan won, between the read and the write.
  if "ACCRUAL_REPLAN_CONFLICT" in message:
    return OperationOutcome(ok=False, code="ACCRUAL_REPLAN_CONFLICT")
  code = pg_error_code(error) if isinstance(error, DBAPIError) else getattr(error, "code", None)
  if code == "42501":
    return OperationOutcome(ok=False, code="FORBIDDEN")
  ctx.log.error("replan_accrual_installments failed", error=message, scheduleId=schedule_id)
  return OperationOutcome(ok=False, code="ACCRUAL_REPLAN_FAILED")


async def replan_remaining_installments(
  ctx: OperationContext, schedule_id: str, change: Mapping[str, Any], *, dry_run: bool = False, today: str | None = None
) -> OperationOutcome:
  """replanRemainingInstallments, "Ändra periodisering": re-plan the months of a schedule that are not yet posted.
  `change` is {"period_end"?, "release_day"?}: the period's new last day, and the day each month books on (1-31, clamped
  to the month's last day; None is the first of the month); a missing key is unchanged. Posted months and their verifikat
  stay exactly as they are; what remains is split equally over the calendar months of the new period that have no posted
  month. A deferral only: an upplupen kostnad books each month's last day before its invoice.

  Months whose day has already come are then booked at once, as at creation. The one service behind the dashboard route,
  the v1 endpoint and the staged MCP tool; a dry run answers the before and after months and writes nothing."""
  try:
    planned = await _plan_replan(ctx, schedule_id, change)
  except AccrualScheduleNotFoundError:
    return OperationOutcome(ok=False, code="ACCRUAL_NOT_FOUND")
  except AccrualScheduleNotActiveError as e:
    return OperationOutcome(ok=False, code="ACCRUAL_NOT_ACTIVE", details={"currentStatus": e.current_status})
  except AccrualReplanInvalidError as e:
    return OperationOutcome(ok=False, code="ACCRUAL_REPLAN_INVALID", details={"reason": e.reason}, message_sv=str(e))

  result = planned.result
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview=dict(result))

  try:
    async with ctx.session.begin_nested():
      await replan_accrual_installments(
        ctx.session, ctx.company_id, schedule_id, ctx.user_id, result["period_end_after"], result["release_day_after"], planned.plan
      )
  except Exception as error:
    return _replan_failure(ctx, schedule_id, error)

  catch_up = await post_due_installments(ctx.session, ctx.company_id, user_id=ctx.user_id, schedule_id=schedule_id, today=today)
  if catch_up.failed > 0:
    log.warning(
      "accrual catch-up posting after re-plan failed for some installments", companyId=str(ctx.company_id), scheduleId=schedule_id, failed=catch_up.failed
    )
  return OperationOutcome(ok=True, data={**result, "posted_now": catch_up.posted})


# ── cancelSchedulesForSource / cancelSchedules ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CancelSchedulesResult:
  cancelled_schedules: int
  reversed_entries: int
  failed_reversals: int


type _FiscalYearBounds = tuple[str, str]


def _is_already_reversed(error: Exception) -> bool:
  return isinstance(error, EntryAlreadyReversedError) or (
    isinstance(error, CannotReverseNonPostedError) and getattr(error, "currentStatus", None) == "reversed"
  )


def reversal_date_within(year: _FiscalYearBounds | None, reversal_date: str | None) -> str | None:
  """reversalDateWithin: the credit date when it lies inside the verifikat's own fiscal year (its first and last day),
  else None: a storno is numbered and booked in its original's year, so it then takes the verifikat's own date."""
  return reversal_date if reversal_date and year and year[0] <= reversal_date <= year[1] else None


async def _storno_dissolution(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, schedule: Mapping[str, Any], entry_id: str, reversal_date: str | None
) -> None:
  """stornoDissolution: storno a dissolution through the posting port, recording ledger.storno of the schedule's invoice,
  user_created: the invoice was credited. The TS's system_derived storno undoes its own duplicate after a lost claim,
  which cannot happen here (the claim and the posting are one transaction)."""
  await posting_port.reverse_journal_entry(
    session,
    company_id,
    user_id,
    entry_id=entry_id,
    reversal_date=reversal_date,
    event=lambda: accrual_storno_business_event(schedule=schedule, occurred_on=today_iso_stockholm(), link_basis=dict(link_basis_columns("user_created"))),
  )


async def _storno_installment_dissolution(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  schedule: Mapping[str, Any],
  entry_id: str,
  own_year: _FiscalYearBounds | None,
  reversal_date: str | None,
) -> bool:
  """stornoInstallmentDissolution: storno a posted month's dissolution for a credit. True when a storno was booked,
  False when nothing was left to reverse. Raises when a storno fails.

  A dissolution that is already stornoed was undone by an earlier (partially failed) cancel run, which is fine, or by a
  rättelse: correct_entry posts the corrected month as a new verifikat while the installment keeps pointing at the
  original, so the books still carry the month. Its live correction is stornoed in its place, or the credit leaves it
  standing on the interim account and on the cost or revenue account."""
  try:
    await _storno_dissolution(session, company_id, user_id, schedule, entry_id, reversal_date_within(own_year, reversal_date))
    return True
  except Exception as error:
    if not _is_already_reversed(error):
      raise

  live = await live_entry_of(session, company_id, entry_id)
  if live.exhausted:
    raise RuntimeError("rättelsekedjan är för lång för att följas")
  if live.id is None:
    return False

  try:
    async with session.begin_nested():
      live_year = (
        await session.execute(
          text("""
            SELECT to_char(fp.period_start, 'YYYY-MM-DD'), to_char(fp.period_end, 'YYYY-MM-DD')
              FROM journal_entries je JOIN fiscal_periods fp ON fp.id = je.fiscal_period_id
             WHERE je.company_id = :c AND je.id = CAST(CAST(:id AS text) AS uuid)
          """),
          {"c": str(company_id), "id": live.id},
        )
      ).one_or_none()
  except DBAPIError as e:
    raise RuntimeError(f"Failed to load the corrected dissolution: {pg_error_message(e)}") from e
  try:
    await _storno_dissolution(
      session, company_id, user_id, schedule, live.id, reversal_date_within(cast(_FiscalYearBounds, tuple(live_year)) if live_year else None, reversal_date)
    )
    return True
  except Exception as error:
    if _is_already_reversed(error):
      return False
    raise


async def cancel_schedules_for_source(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  *,
  supplier_invoice_id: str | None = None,
  invoice_id: str | None = None,
  reversal_date: str | None = None,
) -> CancelSchedulesResult:
  """cancelSchedulesForSource: when the source invoice is credited, cancel its schedules (cancel_schedules), so origin +
  dissolutions + stornos + credit net to zero. Callers surface failed_reversals > 0 as a warning. `reversal_date` (the
  credit note's date) dates a dissolution's storno only when it lies inside that dissolution's own fiscal year."""
  if not supplier_invoice_id and not invoice_id:
    raise ValueError("cancelSchedulesForSource requires a source invoice id")
  column, source = ("supplier_invoice_id", supplier_invoice_id) if supplier_invoice_id else ("invoice_id", invoice_id)
  try:
    async with session.begin_nested():
      schedules = [
        pg_row(r)
        for r in (
          await session.execute(
            text(f"SELECT * FROM accrual_schedules WHERE company_id = :c AND status <> 'cancelled' AND {column} = CAST(:src AS uuid)"),
            {"c": str(company_id), "src": source},
          )
        ).mappings()
      ]
  except DBAPIError as e:
    raise RuntimeError(f"Failed to load accrual schedules: {pg_error_message(e)}") from e
  return await cancel_schedules(session, company_id, user_id, schedules, reversal_date=reversal_date, failure_prefix="Storno vid kreditering misslyckades")


async def cancel_schedules(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  schedules: Sequence[Mapping[str, Any]],
  *,
  failure_prefix: str,
  reversal_date: str | None = None,
) -> CancelSchedulesResult:
  """cancelSchedules: undo what each schedule booked: cancel its pending months, storno every posted dissolution and mark
  it cancelled, so the interim account holds the whole amount again. The credit of an invoice and the undo of a manual
  periodisering (accruals/manual.ts) run the same steps; `failure_prefix` names the action in a stuck month's last_error.
  A schedule whose stornos did not all go through stays active, so the UI keeps showing the un-reversed remainder."""
  cancelled = reversed_count = failed = 0
  for schedule in schedules:
    # Pending months first, so the posting cron cannot book new dissolutions for a credited invoice meanwhile.
    await _quiet(
      session,
      text("UPDATE accrual_schedule_installments SET status = 'cancelled' WHERE company_id = :c AND schedule_id = CAST(:s AS uuid) AND status = 'pending'"),
      {"c": str(company_id), "s": schedule["id"]},
    )
    # The dissolution's own fiscal year rides along: its storno may take the credit date only inside that year.
    posted = await _quiet(
      session,
      text("""
        SELECT i.id::text, i.journal_entry_id::text, to_char(fp.period_start, 'YYYY-MM-DD'), to_char(fp.period_end, 'YYYY-MM-DD')
          FROM accrual_schedule_installments i
          LEFT JOIN journal_entries je ON je.id = i.journal_entry_id
          LEFT JOIN fiscal_periods fp ON fp.id = je.fiscal_period_id
         WHERE i.company_id = :c AND i.schedule_id = CAST(:s AS uuid) AND i.status = 'posted'
         ORDER BY i.period_month
      """),
      {"c": str(company_id), "s": schedule["id"]},
    )
    schedule_failures = 0
    for installment_id, journal_entry_id, year_start, year_end in posted.all() if posted is not None else []:
      if not journal_entry_id:
        continue
      try:
        own_year = (year_start, year_end) if year_start else None
        if await _storno_installment_dissolution(session, company_id, user_id, schedule, journal_entry_id, own_year, reversal_date):
          reversed_count += 1
      except Exception as error:
        schedule_failures += 1
        message = _message(error)
        log.warning(
          "could not reverse accrual dissolution during cancel",
          companyId=str(company_id),
          scheduleId=schedule["id"],
          journalEntryId=journal_entry_id,
          message=message,
        )
        # Posted installments freeze their financial fields, but last_error stays writable: surface the stuck storno.
        await _quiet(
          session,
          text("UPDATE accrual_schedule_installments SET last_error = :e WHERE id = CAST(:id AS uuid) AND company_id = :c"),
          {"e": f"{failure_prefix}: {message}", "id": installment_id, "c": str(company_id)},
        )
    if schedule_failures > 0:
      failed += schedule_failures
      continue
    await _quiet(
      session,
      text("UPDATE accrual_schedules SET status = 'cancelled' WHERE id = CAST(:id AS uuid) AND company_id = :c"),
      {"id": schedule["id"], "c": str(company_id)},
    )
    cancelled += 1
  return CancelSchedulesResult(cancelled_schedules=cancelled, reversed_entries=reversed_count, failed_reversals=failed)
