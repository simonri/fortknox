"""Periodisering (accrual schedule) service (lib/bookkeeping/accruals/service.ts).

Ported early by bookkeeping.api.01: postDueInstallments and dissolveScheduleNow with their helpers (fetchLockDateFloor,
findNextOpenPeriodStart, dissolutionLines, completeScheduleIfDone); createAccrualSchedule and
cancelSchedulesForSource by bookkeeping.api.02.

Supabase calls whose error the TS ignored run in a savepoint (a refusal never fails the run); the installment claim
and the schedule completion keep the TS's compare-and-set filters.
"""

# ruff: noqa: TRY400 - log.error is the TS log.error, logged without a traceback

import json
import time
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
from api.bookkeeping.accruals_accounts import is_accrued_cost_account, is_accrued_income_account
from api.bookkeeping.accruals_compute import compute_installments, day_after, deferral_release_date, first_of_month, max_iso_date
from api.bookkeeping.accruals_errors import AccrualNothingToDissolveError, AccrualScheduleNotActiveError, AccrualScheduleNotFoundError
from api.bookkeeping.rows import pg_error_message, pg_row
from api.bookkeeping.service import CannotReverseNonPostedError, EntryAlreadyReversedError
from api.common.dates import today_iso_stockholm, today_iso_utc
from api.common.db import DBContext, set_session_context
from api.dimensions import service as dimensions
from api.money import round_ore, sum_ore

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


def is_accrued_schedule(schedule: dict[str, Any]) -> bool:
  """An upplupen kostnad (29xx on an expense) or intäkt (17xx on revenue), not a deferral."""
  return (
    is_accrued_cost_account(schedule.get("balance_account"))
    if schedule.get("direction") == "expense"
    else is_accrued_income_account(schedule.get("balance_account"))
  )


def installment_due_date(schedule: dict[str, Any], period_month: str) -> str:
  """installmentDueDate (ported early by bookkeeping.delta.02, the accrual list's due count): the day a month of
  `schedule` falls due, its release day for a deferral and its month's first day for an upplupen kostnad or intäkt."""
  return first_of_month(period_month) if is_accrued_schedule(schedule) else deferral_release_date(period_month, schedule.get("release_day"))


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
  a deferral's month waits for its release day; ported early by bookkeeping.delta.02, so the list's due_count and what
  posts agree), one verifikat each, CAS claimed pending→posted so a concurrent runner never double-books; one failure
  never blocks the rest. Cron runs fall back to each schedule's creator as the acting user. `deadline` (epoch ms, the
  cron's time budget; ported early by bookkeeping.delta.02) stops it starting further months: those stay pending,
  counted in `deferred`."""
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

  for index, installment in enumerate(due):
    # A month not started stays pending, untouched: the next run takes it.
    if deadline is not None and now_ms() >= deadline:
      result.deferred = len(due) - index
      break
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


# ── createAccrualSchedule / cancelSchedulesForSource (bookkeeping.api.02) ─────────────────────────────────────


@dataclass(frozen=True, slots=True)
class AccrualScheduleSpec:
  """AccrualScheduleSpec: one deferred invoice line."""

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
                (user_id, company_id, direction, supplier_invoice_id, supplier_invoice_item_id, invoice_id, invoice_item_id, balance_account,
                 target_account, total_amount, period_start, period_end, months, origin_journal_entry_id, posting_floor_date, status,
                 description, dimensions)
              VALUES (:u, :c, :direction, CAST(:si AS uuid), CAST(:sii AS uuid), CAST(:inv AS uuid), CAST(:ii AS uuid), :balance, :target, :total,
                      CAST(CAST(:start AS text) AS date), CAST(CAST(:end AS text) AS date), :months, CAST(:origin AS uuid),
                      CAST(CAST(:floor AS text) AS date), 'active', :description, CAST(:dims AS jsonb))
              RETURNING *
            """),
            {
              "u": str(user_id),
              "c": str(company_id),
              "direction": spec.direction,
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


@dataclass(frozen=True, slots=True)
class CancelSchedulesResult:
  cancelled_schedules: int
  reversed_entries: int
  failed_reversals: int


async def cancel_schedules_for_source(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  *,
  supplier_invoice_id: str | None = None,
  invoice_id: str | None = None,
  reversal_date: str | None = None,
) -> CancelSchedulesResult:
  """cancelSchedulesForSource: when the source invoice is credited, cancel its schedules' pending months and storno
  every posted dissolution, so origin + dissolutions + stornos + credit net to zero. A schedule is cancelled only when
  ALL its posted dissolutions reversed cleanly; otherwise it stays active and the stuck installments get a
  descriptive last_error (callers surface failed_reversals > 0 as a warning)."""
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

  cancelled = reversed_count = failed = 0
  for schedule in schedules:
    # Pending months first, so the posting cron cannot book new dissolutions for a credited invoice meanwhile.
    await _quiet(
      session,
      text("UPDATE accrual_schedule_installments SET status = 'cancelled' WHERE company_id = :c AND schedule_id = CAST(:s AS uuid) AND status = 'pending'"),
      {"c": str(company_id), "s": schedule["id"]},
    )
    posted = await _quiet(
      session,
      text("""
        SELECT id::text, journal_entry_id::text FROM accrual_schedule_installments
         WHERE company_id = :c AND schedule_id = CAST(:s AS uuid) AND status = 'posted'
      """),
      {"c": str(company_id), "s": schedule["id"]},
    )
    schedule_failures = 0
    for installment_id, journal_entry_id in posted.all() if posted is not None else []:
      if not journal_entry_id:
        continue
      try:
        await engine.reverse_entry(session, company_id, user_id, journal_entry_id, reversal_date)
        reversed_count += 1
      except Exception as error:
        # A dissolution stornoed by an earlier (partially failed) cancel run is fine: idempotent re-credit.
        if isinstance(error, EntryAlreadyReversedError) or (
          isinstance(error, CannotReverseNonPostedError) and getattr(error, "currentStatus", None) == "reversed"
        ):
          continue
        schedule_failures += 1
        message = _message(error)
        log.warning(
          "could not reverse accrual dissolution during cancel",
          companyId=str(company_id),
          scheduleId=schedule["id"],
          journalEntryId=journal_entry_id,
          message=message,
        )
        # Posted installments freeze their financial fields, but last_error stays writable.
        await _quiet(
          session,
          text("UPDATE accrual_schedule_installments SET last_error = :e WHERE id = CAST(:id AS uuid) AND company_id = :c"),
          {"e": f"Storno vid kreditering misslyckades: {message}", "id": installment_id, "c": str(company_id)},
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
