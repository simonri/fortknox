"""The purchasing crons (PLAN 4.5): Dramatiq actors replacing their placeholders in api.worker.cron_placeholders.

- `supplier_invoices.underlag_reconcile` (45 5 * * *): port of
  src/app/api/extensions/invoice-inbox/underlag-reconcile/cron/route.ts (purchasing.api.01). Daily repair of inbox
  items stranded on already-booked transactions (#1548), through banking's reconcile_stranded_inbox_underlag.
- `supplier_invoices.inbox_sweep` (*/2 * * * *): port of src/app/api/extensions/invoice-inbox/sweep/cron/route.ts
  (purchasing.api.01). Crash recovery for the staged upload (inbox_sweep.run_inbox_sweep): stale 'processing' rows
  flipped to 'received', and the two Arkiv routing passes.
- `supplier_invoices.update_overdue` (0 6 * * *): the pg_cron job `SELECT public.update_overdue_supplier_invoices()`
  (db_objects: purchasing, python_job), ported here with it.
- `supplier_invoices.attest_mail` (*/5 * * * *): port of src/app/api/supplier-invoices/attest-mail/cron/route.ts
  (purchasing.api.07). The batched attest request (attest_mail_run.py), then the sweep of approvals stuck in
  'committing', which would otherwise stay invisible until the nightly expire cron.
- `supplier_invoices.attest_mail_follow_up` (15 6 * * *): port of attest-mail/follow-up/cron/route.ts
  (purchasing.api.07). Reminders before the due date and the registrant's notices.

No CRON_SECRET and no maxDuration: a run is an actor, its JSON summary the return value. The two inbox crons are
skipped where the invoice-inbox extension is not enabled (with_cron_context's require_extension). Cross-company by design.
"""

import time
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as agent_service
from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.supplier_invoices import attest_mail_run, inbox_sweep
from api.supplier_invoices.inbox_common import CHECK_NEVER_CHECKED_ACTOR
from api.supplier_invoices.upload_and_extract import DEFERRED_EXTRACTION_ACTOR, run_deferred_extraction
from api.transactions.inbox_underlag_reconcile import reconcile_stranded_inbox_underlag
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

UNDERLAG_RECONCILE_ACTOR_ID = "cron.invoice_inbox_underlag_reconcile"


async def run_underlag_reconcile(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  """Re-run the underlag propagation for matched items whose transaction is booked but whose stamp never landed, and
  count the permanent conflicts (a document anchored to another verifikat). Idempotent and safe to overlap."""
  summary = await reconcile_stranded_inbox_underlag(session, execute=True, log=ctx.log, actor_id=UNDERLAG_RECONCILE_ACTOR_ID)
  ctx.log.info("invoice inbox underlag reconcile complete", **summary)
  return {"data": dict(summary)}


async def run_inbox_sweep(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  """The sweep pass. Overlap with a slow previous run is safe: the flip is a guarded claim on status='processing' with
  extracted_data still NULL."""
  summary = await inbox_sweep.run_inbox_sweep(session)
  ctx.log.info("invoice inbox sweep complete", **summary)
  return {"data": dict(summary)}


async def update_overdue_supplier_invoices(session: AsyncSession) -> None:
  """update_overdue_supplier_invoices(): flip open, unpaid, past-due supplier invoices to 'overdue' and the exact
  inverse back (approved when approved_at is set, registered otherwise). 0.005 mirrors the fully-paid threshold of the
  payment paths; credit notes are not payables; a company mid migration reset is left alone. Past due is counted from the
  Swedish day."""
  await session.execute(
    text("""
      UPDATE supplier_invoices si SET status = 'overdue', updated_at = NOW()
       WHERE si.due_date < public.stockholm_today()
         AND si.status IN ('registered', 'approved')
         AND si.remaining_amount > 0.005
         AND COALESCE(si.is_credit_note, false) = false
         AND NOT EXISTS (SELECT 1 FROM company_migration_resets r WHERE r.source_company_id = si.company_id)
    """)
  )
  await session.execute(
    text("""
      UPDATE supplier_invoices si
         SET status = CASE WHEN si.approved_at IS NOT NULL THEN 'approved' ELSE 'registered' END, updated_at = NOW()
       WHERE si.status = 'overdue'
         AND si.due_date >= public.stockholm_today()
         AND si.remaining_amount > 0.005
         AND COALESCE(si.is_credit_note, false) = false
         AND NOT EXISTS (SELECT 1 FROM company_migration_resets r WHERE r.source_company_id = si.company_id)
    """)
  )


# The stuck-operation sweep is not started this late into a run: skipped, it runs with the next round five minutes later.
STUCK_SWEEP_START_BUDGET_MS = 240_000


def _now_ms() -> float:
  return time.monotonic() * 1000


async def run_attest_mail(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  """The batched attest request, then the sweep of approvals stuck in 'committing'. The sweep comes after the round, so
  it never moves the round's own budgets, and is isolated: a failed sweep never fails the round. What keeps failing here
  is a warning; the nightly expire cron runs the same sweep and logs it as an error."""
  started = _now_ms()
  result = await attest_mail_run.run_attest_request_round(session, ctx.log)
  ctx.log.info("attest request round summary", **result)
  stuck: dict[str, Any]
  if _now_ms() - started >= STUCK_SWEEP_START_BUDGET_MS:
    stuck = {"skipped": "out_of_time"}
  else:
    try:
      stuck = dict(await agent_service.recover_stuck_committing_operations(session, log=ctx.log, failure_level="warn"))
    except Exception as error:
      ctx.log.warning("pending_op_recovery sweep failed; the nightly expire cron sweeps too", error=str(error))
      stuck = {"error": "recovery_sweep_failed"}
  return {**result, "stuck_operations": stuck}


async def run_attest_mail_follow_up(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  result = await attest_mail_run.run_attest_follow_ups(session, ctx.log)
  ctx.log.info("attest follow-up summary", **result)
  return result


async def _run(name: str, run: Any, *, require_extension: str | None = None) -> Any:
  @with_cron_context(name, require_extension=require_extension)
  async def wrapped(ctx: CronContext) -> Any:
    with db_context(DBContext(actor_type="cron", actor_label=name)):
      async with AsyncSessionMaker() as session:
        result = await run(session, ctx)
        await session.commit()
        return result

  return await wrapped()


@actor(actor_name="supplier_invoices.underlag_reconcile", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("45 5 * * *"))
async def supplier_invoices_underlag_reconcile() -> None:
  await _run(UNDERLAG_RECONCILE_ACTOR_ID, run_underlag_reconcile, require_extension="invoice-inbox")


@actor(actor_name="supplier_invoices.inbox_sweep", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("*/2 * * * *"))
async def supplier_invoices_inbox_sweep() -> None:
  await _run("cron.invoice_inbox_sweep", run_inbox_sweep, require_extension="invoice-inbox")


async def _update_overdue(session: AsyncSession, _ctx: CronContext) -> None:
  await update_overdue_supplier_invoices(session)


@actor(actor_name="supplier_invoices.update_overdue", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("0 6 * * *"))
async def supplier_invoices_update_overdue() -> None:
  await _run("cron.update_overdue_supplier_invoices", _update_overdue)


@actor(actor_name="supplier_invoices.attest_mail", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("*/5 * * * *"))
async def supplier_invoices_attest_mail() -> None:
  await _run("cron.attest_mail_requests", run_attest_mail)


@actor(actor_name="supplier_invoices.attest_mail_follow_up", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("15 6 * * *"))
async def supplier_invoices_attest_mail_follow_up() -> None:
  await _run("cron.attest_mail_follow_ups", run_attest_mail_follow_up)


@actor(actor_name=DEFERRED_EXTRACTION_ACTOR, priority=TaskPriority.MEDIUM, max_retries=0)
async def supplier_invoices_inbox_deferred_extraction(job: dict[str, Any]) -> None:
  """The staged web upload's extraction (purchasing.api.02, the TS's after() worker): flushed after the upload
  committed, the bytes read back from the archive. Never retried: a retry would run the paid extraction again, and the
  sweep cron recovers a row the job never flipped."""
  company_id = job.get("companyId")
  with db_context(DBContext(company_id=UUID(company_id) if isinstance(company_id, str) else None, actor_type="system", actor_label="invoice-inbox-extract")):
    async with AsyncSessionMaker() as session:
      await run_deferred_extraction(session, job)
      await session.commit()


@actor(actor_name=CHECK_NEVER_CHECKED_ACTOR, priority=TaskPriority.LOW, max_retries=0)
async def supplier_invoices_inbox_check_never_checked(job: dict[str, Any]) -> None:
  """Look in the bank for the inbox items a list read found never checked (the TS's after() on GET /items). Each item is
  claimed first, so an overlapping read checks none twice; a failure waits for the next list read."""
  company_id = UUID(str(job["companyId"]))
  with db_context(DBContext(company_id=company_id, actor_type="system", actor_label="invoice-inbox-bank-check")):
    async with AsyncSessionMaker() as session:
      await agent_service.check_never_checked_inbox_items(session, company_id, job["itemIds"])
      await session.commit()
