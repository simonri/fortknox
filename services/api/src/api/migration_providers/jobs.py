"""The provider migration crons (PLAN 4.5), Dramatiq actors replacing their placeholders in api.worker.cron_placeholders.
Ports of the routes under src/app/api/extensions/arcim-migration/:

- `migration_providers.arcim_cleanup` (*/5 * * * *): cleanup/cron. Purges abandoned OAuth states and handoffs even when
  their consent is retained, then seals a batch of provider tokens still stored in plaintext from before accounted#58.
- `migration_providers.arcim_worker` (* * * * *): worker/cron, the migration job worker.
- `migration_providers.arcim_complete_invoice_lines` (20 * * * *): complete-invoice-lines/cron.

No CRON_SECRET and no maxDuration: a run is an actor, its JSON summary the return value. Cross-company by design.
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
from api.migration_providers import complete_bokio_supplier_invoices, invoice_completion_worker, service
from api.migration_providers.consent_tokens import seal_legacy_consent_tokens
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

RUN_BUDGET_MS: Final = 240_000
SUPPLIER_BUDGET_MS: Final = 90_000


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
