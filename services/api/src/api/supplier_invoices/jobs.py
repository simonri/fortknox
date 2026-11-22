"""The purchasing crons (PLAN 4.5): Dramatiq actors replacing their placeholders in api.worker.cron_placeholders.

- `supplier_invoices.underlag_reconcile` (45 5 * * *): port of
  src/app/api/extensions/invoice-inbox/underlag-reconcile/cron/route.ts (purchasing.api.01). Daily repair of inbox
  items stranded on already-booked transactions (#1548), through banking's reconcile_stranded_inbox_underlag.
- `supplier_invoices.inbox_sweep` (*/2 * * * *): port of src/app/api/extensions/invoice-inbox/sweep/cron/route.ts
  (purchasing.api.01). Crash recovery for the staged upload (inbox_sweep.run_inbox_sweep): stale 'processing' rows
  flipped to 'received', and the two Arkiv routing passes.
- `supplier_invoices.update_overdue` (0 6 * * *): the pg_cron job `SELECT public.update_overdue_supplier_invoices()`
  (db_objects: purchasing, python_job), ported here with it.

No CRON_SECRET and no maxDuration: a run is an actor, its JSON summary the return value. A disabled extension's 503
`{ error, code: 'EXTENSION_DISABLED' }` is ExtensionDisabled (a cron has no response). Cross-company by design.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.integrations.loader import load_extensions
from api.integrations.registry import extension_registry
from api.supplier_invoices import inbox_sweep
from api.supplier_invoices.upload_and_extract import DEFERRED_EXTRACTION_ACTOR, run_deferred_extraction
from api.transactions.inbox_underlag_reconcile import reconcile_stranded_inbox_underlag
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

UNDERLAG_RECONCILE_ACTOR_ID = "cron.invoice_inbox_underlag_reconcile"


class ExtensionDisabled(RuntimeError):
  """The TS's 503 `{ error: 'Invoice inbox extension is not enabled', code: 'EXTENSION_DISABLED' }`."""

  code = "EXTENSION_DISABLED"


def require_invoice_inbox(ctx: CronContext) -> None:
  """The registry is what switches an extension on: a scheduled-but-disabled cron fails visibly instead of quietly
  doing the work anyway."""
  load_extensions()
  if not extension_registry.get("invoice-inbox"):
    ctx.log.warning("invoice-inbox extension is not enabled; cron refused")
    raise ExtensionDisabled("Invoice inbox extension is not enabled")


async def run_underlag_reconcile(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  """Re-run the underlag propagation for matched items whose transaction is booked but whose stamp never landed, and
  count the permanent conflicts (a document anchored to another verifikat). Idempotent and safe to overlap."""
  require_invoice_inbox(ctx)
  summary = await reconcile_stranded_inbox_underlag(session, execute=True, log=ctx.log, actor_id=UNDERLAG_RECONCILE_ACTOR_ID)
  ctx.log.info("invoice inbox underlag reconcile complete", **summary)
  return {"data": dict(summary)}


async def run_inbox_sweep(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  """The sweep pass, behind the same registry gate. Overlap with a slow previous run is safe: the flip is a guarded
  claim on status='processing' with extracted_data still NULL."""
  require_invoice_inbox(ctx)
  summary = await inbox_sweep.run_inbox_sweep(session)
  ctx.log.info("invoice inbox sweep complete", **summary)
  return {"data": dict(summary)}


async def update_overdue_supplier_invoices(session: AsyncSession) -> None:
  """update_overdue_supplier_invoices(): flip open, unpaid, past-due supplier invoices to 'overdue' and the exact
  inverse back (approved when approved_at is set, registered otherwise). 0.005 mirrors the fully-paid threshold of the
  payment paths; credit notes are not payables; a company mid migration reset is left alone."""
  await session.execute(
    text("""
      UPDATE supplier_invoices si SET status = 'overdue', updated_at = NOW()
       WHERE si.due_date < CURRENT_DATE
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
         AND si.due_date >= CURRENT_DATE
         AND si.remaining_amount > 0.005
         AND COALESCE(si.is_credit_note, false) = false
         AND NOT EXISTS (SELECT 1 FROM company_migration_resets r WHERE r.source_company_id = si.company_id)
    """)
  )


async def _run(name: str, run: Any) -> Any:
  @with_cron_context(name)
  async def wrapped(ctx: CronContext) -> Any:
    with db_context(DBContext(actor_type="cron", actor_label=name)):
      async with AsyncSessionMaker() as session:
        result = await run(session, ctx)
        await session.commit()
        return result

  return await wrapped()


@actor(actor_name="supplier_invoices.underlag_reconcile", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("45 5 * * *"))
async def supplier_invoices_underlag_reconcile() -> None:
  await _run(UNDERLAG_RECONCILE_ACTOR_ID, run_underlag_reconcile)


@actor(actor_name="supplier_invoices.inbox_sweep", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("*/2 * * * *"))
async def supplier_invoices_inbox_sweep() -> None:
  await _run("cron.invoice_inbox_sweep", run_inbox_sweep)


async def _update_overdue(session: AsyncSession, _ctx: CronContext) -> None:
  await update_overdue_supplier_invoices(session)


@actor(actor_name="supplier_invoices.update_overdue", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("0 6 * * *"))
async def supplier_invoices_update_overdue() -> None:
  await _run("cron.update_overdue_supplier_invoices", _update_overdue)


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
