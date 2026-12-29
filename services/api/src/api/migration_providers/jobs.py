"""The provider migration crons (PLAN 4.5), Dramatiq actors replacing their placeholders in api.worker.cron_placeholders.
Ports of the routes under src/app/api/extensions/arcim-migration/:

- `migration_providers.arcim_cleanup` (*/5 * * * *): cleanup/cron. Purges abandoned OAuth states and handoffs even when
  their consent is retained, then seals a batch of provider tokens still stored in plaintext from before accounted#58.
- `migration_providers.arcim_worker` (* * * * *): worker/cron, the migration job worker.
- `migration_providers.arcim_complete_invoice_lines` (20 * * * *): complete-invoice-lines/cron.
- `migration_providers.arcim_document_import` (* * * * *): document-import/cron. Carries on an underlag run its tab left
  silent, from the cursor the run stopped at (crm#1581).
- `migration_providers.arcim_fortnox_topup` (0 2,4 * * *): fortnox-topup/cron, the nightly top-up for the companies that
  turned it on. It runs after the automatic lock (01:40), so a lock date moved that night is the plan's to read before a
  voucher is written; the second run takes the companies the first did not reach, and finds the others done.
- `migration_providers.arcim_register_repair` (*/5 * * * *): register-repair/cron, one-off (crm#1436): brings the cards
  older imports wrote up to what the import writes today. Remove it and the progress table once every company has an
  outcome.

No CRON_SECRET: a run is an actor, its JSON summary the return value. maxDuration is the actor's time limit where a run
cuts itself off just inside it. Cross-company by design.
"""

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Final

from sqlalchemy import CursorResult, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.migration_providers import (
  complete_bokio_supplier_invoices,
  document_import_continuation,
  fortnox_topup,
  invoice_completion_worker,
  repair_imported_registers,
  service,
)
from api.migration_providers.consent_tokens import seal_legacy_consent_tokens
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

RUN_BUDGET_MS: Final = 240_000
SUPPLIER_BUDGET_MS: Final = 90_000

# The underlag sweep starts no file after 11.5 minutes; the file in flight then, the fold and the release fit in the 100 s
# after it. A slice that still overruns is cut at the hard stop, before the actor's limit.
DOCUMENT_IMPORT_SWEEP_MS: Final = 690_000
DOCUMENT_IMPORT_HARD_STOP_MS: Final = 770_000
DOCUMENT_IMPORT_TIME_LIMIT_MS: Final = 800_000
# No company's top-up is started after ten minutes; one company takes at most five, and is cut at the hard stop.
TOPUP_SWEEP_MS: Final = 600_000
TOPUP_HARD_STOP_MS: Final = 760_000
TOPUP_TIME_LIMIT_MS: Final = 800_000
# The repair's cutoff ends the reading: no company is started and no register page or detail batch is read after it. Card
# writes go on for a minute more and then stop where they are, so every company saves its cursor well inside the limit.
REGISTER_REPAIR_BUDGET_MS: Final = 150_000
REGISTER_REPAIR_TIME_LIMIT_MS: Final = 300_000


@asynccontextmanager
async def _service_session(operation: str) -> AsyncIterator[AsyncSession]:
  with db_context(DBContext(actor_type="cron", actor_label=operation)):
    async with AsyncSessionMaker() as session:
      yield session
      await session.commit()


@with_cron_context("cron.provider_oauth_cleanup")
async def run_oauth_cleanup(ctx: CronContext) -> dict[str, Any]:
  # Each half in a session of its own: the expired states stay deleted when the token pass fails.
  async with _service_session("cron.provider_oauth_cleanup") as session:
    result = await session.execute(text("DELETE FROM provider_otc WHERE expires_at <= :now"), {"now": datetime.now(UTC)})
    assert isinstance(result, CursorResult)
    deleted = result.rowcount
  async with _service_session("cron.provider_oauth_cleanup") as session:
    tokens = await seal_legacy_consent_tokens(session)
  ctx.log.info("provider OAuth cleanup summary", deleted=deleted, legacyTokensFound=tokens.found, legacyTokensSealed=tokens.sealed)
  return {"data": {"deleted": deleted, "legacyTokensSealed": tokens.sealed}}


@with_cron_context("cron.provider_migration_worker", require_extension="arcim-migration")
async def run_migration_worker(ctx: CronContext) -> dict[str, Any]:
  result = await service.run_provider_migration_worker()
  ctx.log.info("provider migration worker finished", **result)
  return {"data": result}


@with_cron_context("cron.arcim_migration_complete_invoice_lines", require_extension="arcim-migration")
async def run_complete_invoice_lines(ctx: CronContext) -> dict[str, Any]:
  # Extension initialization (the wrapper's gate), discovery, credential refresh, provider reads, persistence and
  # reporting share one absolute window.
  operation = "cron.arcim_migration_complete_invoice_lines"
  deadline = ctx.started_at + RUN_BUDGET_MS
  supplier_completion: Any
  try:
    async with _service_session(operation) as session:
      supplier_completion = await complete_bokio_supplier_invoices.run_bokio_supplier_completion(
        session, min(deadline, round(time.time() * 1000) + SUPPLIER_BUDGET_MS)
      )
  except Exception as error:
    # The whole pass failed before any company ran: its queue could not be read. Out of time is the one deferral.
    reason = str(error)
    if reason == "MIGRATION_DEADLINE":
      ctx.log.warning("Bokio supplier completion deferred: out of time")
    else:
      ctx.log.error("Bokio supplier completion failed", exc_info=error, code=getattr(error, "code", None) or reason)  # noqa: TRY400
    supplier_completion = {"failed": True}
  async with _service_session(operation) as session:
    summary = await invoice_completion_worker.run_invoice_completion(session, deadline)
  ctx.log.info("complete-invoice-lines run finished", **summary)
  return {"data": summary, "supplierCompletion": supplier_completion}


@with_cron_context("cron.arcim_migration_document_import", require_extension="arcim-migration")
async def run_document_import(ctx: CronContext) -> dict[str, Any]:
  async with _service_session("cron.arcim_migration_document_import") as session:
    result = await document_import_continuation.run_document_import_continuation(
      session, deadline=ctx.started_at + DOCUMENT_IMPORT_SWEEP_MS, hard_deadline=ctx.started_at + DOCUMENT_IMPORT_HARD_STOP_MS
    )
  ctx.log.info("underlag continuation run finished", **result)
  return {"data": result}


@with_cron_context("cron.arcim_migration_fortnox_topup", require_extension="arcim-migration")
async def run_fortnox_topup(ctx: CronContext) -> dict[str, Any]:
  async with _service_session("cron.arcim_migration_fortnox_topup") as session:
    result = await fortnox_topup.run_fortnox_topups(session, deadline=ctx.started_at + TOPUP_SWEEP_MS, hard_deadline=ctx.started_at + TOPUP_HARD_STOP_MS)
  ctx.log.info("fortnox top-up run finished", **result)
  return {"data": result}


@with_cron_context("cron.arcim_migration_register_repair", require_extension="arcim-migration")
async def run_register_repair(ctx: CronContext) -> dict[str, Any]:
  async with _service_session("cron.arcim_migration_register_repair") as session:
    summary = await repair_imported_registers.run_register_repair(session, ctx.started_at + REGISTER_REPAIR_BUDGET_MS)
  ctx.log.info("register repair run finished", **summary)
  # No company's progress could be saved: the run did no lasting work, so it answers as failed. One company's error is
  # logged by the repair and the others' work stands.
  if summary["worked"] > 0 and summary["errors"] == summary["worked"]:
    raise RuntimeError(f"register repair saved no progress: {summary['errors']} of {summary['worked']} companies failed")
  return {"data": summary}


@actor(actor_name="migration_providers.arcim_cleanup", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("*/5 * * * *"), max_retries=0)
async def arcim_cleanup() -> None:
  await run_oauth_cleanup()


@actor(actor_name="migration_providers.arcim_worker", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("* * * * *"), max_retries=0)
async def arcim_worker() -> None:
  await run_migration_worker()


# Not retried: a lost or failed run is the minute cron's to pick up.
@actor(actor_name=service.RUN_WORKER_ACTOR, max_retries=0)
async def run_job(job_id: str) -> None:
  await service.run_provider_migration_worker(job_id=job_id)


@actor(actor_name="migration_providers.arcim_complete_invoice_lines", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("20 * * * *"), max_retries=0)
async def arcim_complete_invoice_lines() -> None:
  await run_complete_invoice_lines()


@actor(
  actor_name="migration_providers.arcim_document_import",
  priority=TaskPriority.LOW,
  cron_trigger=crontab_trigger("* * * * *"),
  time_limit=DOCUMENT_IMPORT_TIME_LIMIT_MS,
  max_retries=0,
)
async def arcim_document_import() -> None:
  await run_document_import()


@actor(
  actor_name="migration_providers.arcim_fortnox_topup",
  priority=TaskPriority.LOW,
  cron_trigger=crontab_trigger("0 2,4 * * *"),
  time_limit=TOPUP_TIME_LIMIT_MS,
  max_retries=0,
)
async def arcim_fortnox_topup() -> None:
  await run_fortnox_topup()


@actor(
  actor_name="migration_providers.arcim_register_repair",
  priority=TaskPriority.LOW,
  cron_trigger=crontab_trigger("*/5 * * * *"),
  time_limit=REGISTER_REPAIR_TIME_LIMIT_MS,
  max_retries=0,
)
async def arcim_register_repair() -> None:
  await run_register_repair()
