"""Bookkeeping's worker jobs: the accrual posting cron, the automatic lock, the expiry of kept rättelse names,
and the document jobs that run after a request commits.

The accrual posting cron (replaces GET/POST /api/bookkeeping/accruals/post-due/cron, PLAN 4.5).

Daily at 05:15 UTC (Vercel's `15 5 * * *`): posts the monthly periodiseringsverifikat (source_type 'accrual') for
every pending installment whose calendar month has begun. Companies run in isolated try/except; one company's failure
never blocks the rest. Per-installment failures are recorded on the row (last_error) by the service and retried on the
next run.

Idempotency: posting flips the installment pending→posted with a CAS claim, so a retry (or a concurrent manual
"Bokför förfallna") can never double-book a month.

Time: the run stops starting months RUN_BUDGET_MS in, well inside the route's 300 s limit (Accounted's maxDuration),
since one month is a handful of database calls. Months not reached stay pending and are posted by the next run; the
count is logged as an error so a run that keeps falling behind is seen.

First, the drafts killed runs left behind (no voucher number, older than half an hour) are cancelled, in every company
whether or not it has a month due today (cancel_abandoned_accrual_drafts). A failure there is logged and the posting
goes on.

The route answered 500 `{success: false, error}` when the due-installment read failed; the actor raises instead, so
the worker records the failed run. Its summary (`total, succeeded, failed, not_reached, months_deferred,
abandoned_drafts_cancelled, failures, results`) is the actor's return value and its last log line.
"""

from dataclasses import asdict, dataclass, field
from datetime import UTC
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import accruals_service, document_service
from api.bookkeeping.accruals_compute import first_of_month
from api.common.cron_context import CronContext, CronFailure, CronItemContext, with_cron_context
from api.common.dates import today_iso_stockholm
from api.common.db import DBContext, db_context, set_session_context
from api.common.db_error import db_error
from api.common.logger import create_logger
from api.common.run_budget import run_budget
from api.companies import settings_service
from api.companies.auto_lock import auto_lock_target
from api.operations.errors import throw_outcome_failure
from api.vat.service import filed_vat_periods_reopened_by
from api.worker import AsyncSessionMaker, CronTrigger, TaskPriority, actor


@dataclass(slots=True)
class AccrualPostingSummary:
  total: int
  succeeded: int
  failed: int
  failures: list[CronFailure]
  results: list[dict[str, Any]] = field(default_factory=list)
  not_reached: int = 0
  months_deferred: int = 0
  abandoned_drafts_cancelled: int = 0


RUN_BUDGET_MS = 240_000


async def due_company_ids(today_iso: str) -> list[UUID]:
  """The companies with a pending installment whose month has begun, in first-seen order of installment id (the
  route's paged `.order('id')` read, deduplicated)."""
  async with AsyncSessionMaker() as session:
    rows = (
      await session.execute(
        text("SELECT company_id FROM accrual_schedule_installments WHERE status = 'pending' AND period_month <= CAST(:m AS text)::date ORDER BY id ASC"),
        {"m": first_of_month(today_iso)},
      )
    ).scalars()
    return list(dict.fromkeys(rows))


@with_cron_context("cron.accrual_postings")
async def post_due_accruals(ctx: CronContext) -> AccrualPostingSummary:
  today_iso = today_iso_stockholm()

  abandoned = accruals_service.AbandonedDraftsResult()
  try:
    async with AsyncSessionMaker() as session:
      abandoned = await accruals_service.cancel_abandoned_accrual_drafts(session)
      await session.commit()
  except Exception as error:
    ctx.log.error("abandoned accrual drafts not looked for; the posting goes on", error=repr(error))  # noqa: TRY400 - the TS log.error

  try:
    company_ids = await due_company_ids(today_iso)
  except Exception:
    ctx.log.exception("failed to load due accrual installments")
    raise

  ctx.log.info("accrual posting cron starting", companyCount=len(company_ids), todayIso=today_iso)

  results: list[dict[str, Any]] = []
  deadline = ctx.started_at + RUN_BUDGET_MS
  not_reached = 0
  months_deferred = 0

  async def run(company_id: UUID, item_ctx: CronItemContext) -> None:
    nonlocal not_reached, months_deferred
    if accruals_service.now_ms() >= deadline:
      not_reached += 1
      return
    async with AsyncSessionMaker() as session:
      await set_session_context(session, DBContext(company_id=company_id, actor_type="cron"))
      result = await accruals_service.post_due_installments(session, company_id, deadline=deadline)
      await session.commit()
    months_deferred += result.deferred or 0
    results.append({"companyId": str(company_id), "posted": result.posted, "failed": result.failed, "skipped": result.skipped})
    if result.failed > 0:
      item_ctx.log.warning("some accrual installments failed to post", companyId=str(company_id), failed=result.failed)

  summary = await ctx.for_each("company", company_ids, run)

  if not_reached > 0 or months_deferred > 0:
    ctx.log.error(
      "accrual posting stopped at its time budget; the months left stay pending for the next run",
      error="accrual posting run out of time",
      companiesNotReached=not_reached,
      monthsDeferred=months_deferred,
      companyCount=len(company_ids),
    )

  ctx.log.info(
    "accrual posting cron summary",
    total=summary.total,
    succeeded=summary.succeeded,
    failed=summary.failed,
    posted=sum(r["posted"] for r in results),
  )
  return AccrualPostingSummary(
    total=summary.total,
    succeeded=summary.succeeded - not_reached,
    failed=summary.failed,
    failures=summary.failures,
    results=results,
    not_reached=not_reached,
    months_deferred=months_deferred,
    abandoned_drafts_cancelled=abandoned.cancelled,
  )


@actor(
  actor_name="bookkeeping.accruals_post_due",
  priority=TaskPriority.LOW,
  cron_trigger=CronTrigger.from_crontab("15 5 * * *", timezone=UTC),
)
async def bookkeeping_accruals_post_due() -> None:
  await post_due_accruals()


# ── the automatic lock (GET /api/bookkeeping/auto-lock/cron, bookkeeping.api.13) ─────────────────────────────────────


@dataclass(slots=True)
class AutoLockSummary:
  date: str
  companies_with_auto_lock: int
  moved: int
  changed_meanwhile: int
  not_reached: int
  failed: int
  failures: list[dict[str, str]]


@dataclass(frozen=True, slots=True)
class _DueLock:
  company_id: UUID
  created_by: UUID
  locked_through: str | None
  lock_date: str


_AUTO_LOCK_COMPANIES = text("""
  SELECT s.company_id, s.auto_lock_period_days, s.bookkeeping_locked_through::text AS bookkeeping_locked_through, c.created_by
    FROM company_settings s
    JOIN companies c ON c.id = s.company_id
   WHERE s.auto_lock_period_days IS NOT NULL AND c.archived_at IS NULL
   ORDER BY s.company_id
""")


@with_cron_context("cron.bookkeeping_auto_lock")
async def auto_lock_bookkeeping(ctx: CronContext) -> AutoLockSummary:
  """Makes "Automatisk låsning efter" (company_settings.auto_lock_period_days) true: every live company whose lock date
  is behind the setting's floor gets it moved there (api.companies.auto_lock has the rule).

  The move goes through the settings service like any other lock date move, so the audit log records it (as this job: the
  cron actor, no person) and period.lock_date_changed fires, with via 'auto_lock' and the company's creator as its user.

  Idempotent: a second run finds every lock date at its floor, and the service replaces only the lock date this run read,
  so a date somebody saved since is never moved back and two runs at once cannot both move one company. A company whose
  save fails (the database refuses to lock more while an SIE import holds a period, for one) is counted and reported with
  its reason, never stops the rest, and is tried again the next night. A failed read of the companies raises, so the
  worker records the failed run (the route answered 500)."""
  today = today_iso_stockholm()
  async with AsyncSessionMaker() as session:
    rows = (await session.execute(_AUTO_LOCK_COMPANIES)).mappings().all()

  due: list[_DueLock] = []
  for row in rows:
    locked_through = row["bookkeeping_locked_through"]
    lock_date = auto_lock_target({"auto_lock_period_days": row["auto_lock_period_days"], "bookkeeping_locked_through": locked_through}, today)
    if lock_date:
      due.append(_DueLock(row["company_id"], row["created_by"], locked_through, lock_date))

  budget = run_budget(ctx.started_at, RUN_BUDGET_MS, accruals_service.now_ms)
  moved = changed_meanwhile = not_reached = 0

  async def move(item: _DueLock, item_ctx: CronItemContext) -> None:
    nonlocal moved, changed_meanwhile, not_reached
    if not budget.allows():
      not_reached += 1
      return
    async with AsyncSessionMaker() as session:
      await set_session_context(session, DBContext(company_id=item.company_id, actor_type="cron", actor_label="cron.bookkeeping_auto_lock"))
      outcome = await settings_service.update_company_settings(
        session,
        item.company_id,
        item.created_by,
        item_ctx.log.bind(companyId=str(item.company_id)),
        {"bookkeeping_locked_through": item.lock_date},
        admin_verified=True,
        via="auto_lock",
        expected_lock_date=item.locked_through,
        find_reopened_filed_vat_periods=filed_vat_periods_reopened_by,
      )
      if outcome.ok:
        await session.commit()
        moved += 1
        return
    # The lock date changed after it was read above: tomorrow's run decides again.
    if outcome.code == "CONFLICT":
      changed_meanwhile += 1
      return
    # for_each counts the raise; a database refusal keeps its SQLSTATE for the log.
    if isinstance(outcome.error, SQLAlchemyError):
      raise db_error(outcome.error, "Lock date not moved") from outcome.error
    throw_outcome_failure(outcome)

  summary = await ctx.for_each("company", due, move)

  if not_reached > 0:
    ctx.log.error(
      "automatic lock stopped at its time budget; the companies left are locked by the next run",
      error="automatic lock ran out of time",
      notReached=not_reached,
      due=len(due),
    )

  result = AutoLockSummary(
    date=today,
    companies_with_auto_lock=len(rows),
    moved=moved,
    changed_meanwhile=changed_meanwhile,
    not_reached=not_reached,
    failed=summary.failed,
    failures=[{"company_id": str(due[f["index"]].company_id), "error": f["error"]} for f in summary.failures],
  )
  ctx.log.info("automatic lock summary", **asdict(result))
  return result


@actor(
  actor_name="bookkeeping.auto_lock",
  priority=TaskPriority.LOW,
  cron_trigger=CronTrigger.from_crontab("40 1 * * *", timezone=UTC),
)
async def bookkeeping_auto_lock() -> None:
  await auto_lock_bookkeeping()


# ── pg_cron: delete_expired_rattelse_actor_names ─────────────────────────────────────────────────────────────────


async def delete_expired_rattelse_actor_names(session: AsyncSession) -> int:
  """delete_expired_rattelse_actor_names(): drop the names of erased accounts that corrected a company's entries once the
  bevarandetid of the latest corrected year has ended (erase_user_personal_data keeps them). Returns how many."""
  deleted = await session.execute(text("DELETE FROM rattelse_actor_names WHERE retention_expires_at <= stockholm_today() RETURNING 1"))
  return len(deleted.all())


@with_cron_context("cron.rattelse_actor_names_expiry")
async def expire_rattelse_actor_names(ctx: CronContext) -> int:
  """The pg_cron job `SELECT public.delete_expired_rattelse_actor_names()` (daily 03:45 UTC), over every company."""
  async with AsyncSessionMaker() as session:
    deleted = await delete_expired_rattelse_actor_names(session)
    await session.commit()
  ctx.log.info("expired rattelse actor names deleted", deleted=deleted)
  return deleted


@actor(
  actor_name="bookkeeping.delete_expired_rattelse_actor_names",
  priority=TaskPriority.LOW,
  cron_trigger=CronTrigger.from_crontab("45 3 * * *", timezone=UTC),
)
async def bookkeeping_delete_expired_rattelse_actor_names() -> None:
  await expire_rattelse_actor_names()


# ── document jobs flushed after the request commits (document_service) ───────────────────────────────────────────────

_documents_log = create_logger("document-service")


def _company_context(company_id: str | None, label: str) -> DBContext:
  return DBContext(company_id=UUID(company_id) if company_id else None, actor_type="system", actor_label=label)


async def emit_document_uploaded_after_commit(wire: dict[str, Any]) -> None:
  """A deferred document.uploaded (uploadDocument's deferUploadedEvent): every subscriber runs here, after the upload's
  response. Never raises, so a failure is logged once and never retried: a retry would run the paid extraction again."""
  company_id = wire.get("companyId")
  document = wire.get("document") if isinstance(wire.get("document"), dict) else {}
  try:
    with db_context(_company_context(company_id if isinstance(company_id, str) else None, "event:document.uploaded")):
      async with AsyncSessionMaker() as session:
        await document_service.emit_deferred_document_uploaded(session, wire)
        await session.commit()
  except Exception as err:
    _documents_log.error("deferred document.uploaded emit failed", err, {"documentId": document.get("id"), "companyId": company_id})


async def remove_deleted_document_objects(company_id: str, document_id: str, paths: list[str]) -> bool:
  """deleteDocument's object removal, after the row DELETE committed. A row that is still there (the request rolled
  back after enqueueing) keeps its objects, and a file another row names stays (remove_unnamed_document_objects). Returns
  whether the row was gone. A removal error is logged, not raised, as the TS ignored remove()'s error."""
  with db_context(_company_context(company_id, "event:document.deleted")):
    async with AsyncSessionMaker() as session:
      survived = (
        await session.execute(
          text("SELECT 1 FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
          {"id": document_id, "c": company_id},
        )
      ).first()
      if survived is not None:
        _documents_log.warn("document row survived its delete; storage objects kept", {"documentId": document_id, "companyId": company_id})
        return False
      error = await document_service.remove_unnamed_document_objects(session, company_id, document_id, paths)
  if error:
    _documents_log.warn("failed to remove deleted document objects", {"documentId": document_id, "companyId": company_id, "error": error})
  return True


@actor(actor_name=document_service.EMIT_UPLOADED_ACTOR, priority=TaskPriority.MEDIUM, max_retries=0)
async def bookkeeping_emit_document_uploaded(wire: dict[str, Any]) -> None:
  await emit_document_uploaded_after_commit(wire)


@actor(actor_name=document_service.REMOVE_DELETED_OBJECTS_ACTOR, priority=TaskPriority.LOW)
async def bookkeeping_remove_deleted_document_objects(company_id: str, document_id: str, paths: list[str]) -> None:
  await remove_deleted_document_objects(company_id, document_id, paths)
