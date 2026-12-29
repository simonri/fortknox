"""The SIE import's background work:

- `sie.invariants` (15 4 * * 1): port of GET /api/import/sie/invariants/cron, the weekly ledger invariant scan.
- `sie.worker` (every minute): port of GET /api/import/sie/worker/cron, which owns the recovery of every import.
- `sie.run_import`: the worker run a request queues for its own import (the TS's after()).

The cron answered 503 for a violation and 500 for an incomplete scan; the actor raises LedgerInvariantError instead, so
the run is recorded as failed. Cross-company by design."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.invoices import service as invoices
from api.sie import import_invariants, service
from api.sie.import_invariants import CheckFailure, check_failure
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

_OPERATION: Final = "cron.sie_import_invariants"
# No page of the duplicate check starts after this. A started one ends within its 30 s statement timeout.
RUN_BUDGET_MS: Final = 200_000


class LedgerInvariantError(Exception):
  """A violation (503) or a scan that did not finish (500). `result` is what the route answered."""

  def __init__(self, message: str, status: int, result: dict[str, Any]) -> None:
    super().__init__(message)
    self.status = status
    self.result = result


@asynccontextmanager
async def _service_session() -> AsyncIterator[AsyncSession]:
  with db_context(DBContext(actor_type="cron", actor_label=_OPERATION)):
    async with AsyncSessionMaker() as session:
      yield session
      await session.commit()


async def _settle(check: Callable[[AsyncSession], Awaitable[dict[str, Any]]]) -> tuple[dict[str, Any] | None, CheckFailure | None]:
  try:
    async with _service_session() as session:
      return await check(session), None
  except Exception as error:
    return None, check_failure(error)


def _outcome(failure: CheckFailure | None) -> dict[str, Any]:
  return {"finished": False, "code": failure.code} if failure else {"finished": True}


@with_cron_context(_OPERATION)
async def run_invariants(ctx: CronContext) -> dict[str, Any]:
  """The SIE import checks, and the rule that every settled customer invoice has its invoice_payments row (#2019; a
  missing one doubles revenue and VAT at a kontantmetod year end). Each check stands alone, so a slow one does not hide
  the others. A violation outranks an incomplete scan."""
  jobs, jobs_failure = await _settle(import_invariants.check_sie_import_job_invariants)
  payment_rows, payment_rows_failure = await _settle(invoices.check_invoice_payment_row_invariant)
  async with _service_session() as session:
    scan = await import_invariants.scan_sie_import_duplicate_vouchers(session, deadline=ctx.started_at + RUN_BUDGET_MS)

  counts = asdict(scan)
  duplicates: dict[str, Any] = {key: counts.pop(key) for key in ("finished", "companies_checked", "last_company_id")}
  stopped, _ = counts.pop("stopped"), counts.pop("failure")
  if stopped:
    duplicates["stopped"] = stopped
  if scan.failure:
    duplicates["code"] = scan.failure.code
  data = {**counts, **(jobs or {})}
  checks = {"sie_import_jobs": _outcome(jobs_failure), "sie_import_duplicates": duplicates, "invoice_payment_rows": _outcome(payment_rows_failure)}
  complete = all(check["finished"] for check in checks.values())
  result = {"data": data, "paymentRows": payment_rows, "complete": complete, "checks": checks}

  broken = scan.duplicate_groups + (jobs["missing_holds"] + jobs["stale_holds"] if jobs else 0) > 0
  if broken:
    ctx.log.error("SIE ledger invariant violated", error="SIE_IMPORT_INVARIANT", alert=True, **data)
  elif jobs and scan.finished:
    ctx.log.info("SIE ledger invariants checked", **data)
  payment_rows_broken = payment_rows is not None and payment_rows["missing_payment_rows"] > 0
  if payment_rows_broken:
    ctx.log.error("Invoice payment-row invariant violated", error="INVOICE_PAYMENT_ROW_INVARIANT", alert=True, **(payment_rows or {}))
  elif payment_rows is not None:
    ctx.log.info("Invoice payment-row invariant checked", **payment_rows)
  if not complete:
    failures = {"sie_import_jobs": jobs_failure, "sie_import_duplicates": scan.failure, "invoice_payment_rows": payment_rows_failure}
    ctx.log.error(
      "Ledger invariant scan incomplete",
      error="LEDGER_INVARIANT_SCAN_INCOMPLETE",
      alert=True,
      checks=checks,
      failures={name: failure.message for name, failure in failures.items() if failure},
    )

  if broken or payment_rows_broken:
    raise LedgerInvariantError("Ledger invariant violated", 503, result)
  if not complete:
    raise LedgerInvariantError("Ledger invariant scan incomplete", 500, result)
  return result


@actor(actor_name="sie.invariants", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("15 4 * * 1"), max_retries=0)
async def invariants() -> None:
  await run_invariants()


@with_cron_context("cron.sie_import_worker")
async def run_worker(ctx: CronContext) -> dict[str, Any]:
  """Two claimers, whose ownership the database decides, and beside them (never after: a long import must not starve it) the
  recovery of post-import bank sweeps (#2835)."""
  sweeps, *runs = await asyncio.gather(service.run_pending_sie_bank_sweeps(), service.run_sie_worker(), service.run_sie_worker())
  data = {key: sum(run[key] for run in runs) for key in ("jobs", "chunks")} | {"bankSweeps": sweeps}
  ctx.log.info("SIE worker completed invocation", **data)
  return data


@actor(actor_name="sie.worker", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("* * * * *"), max_retries=0)
async def worker() -> None:
  await run_worker()


# Not retried: a lost or failed run is the minute cron's to pick up, as it was the worker cron's in the TS.
@actor(actor_name=service.RUN_WORKER_ACTOR, max_retries=0)
async def run_import(import_id: str) -> None:
  await service.run_sie_worker(import_id=import_id)
