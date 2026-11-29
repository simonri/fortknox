"""The purchasing expenses crons (PLAN 4.5): Dramatiq actors replacing their placeholders in api.worker.cron_placeholders.

- `expenses.receipt_hunt` (30 5 * * * UTC): port of src/app/api/receipt-hunt/cron/route.ts (purchasing.api.01).
  Pairs unbooked card purchases that have no receipt with the unconsumed underlag the company already holds, and
  stages each pairing for approval; after the 05:00 bank sync, so the night's transactions are swept the same
  morning. Writes nothing to the journal. Deliberately does not search mailboxes yet (a sweep of one real mailbox
  outran the function budget): POST /receipt-hunt/run is the button that does.

Scoped to RECEIPT_HUNT_COMPANY_IDS while piloted: unset means the hunt runs for nobody, so a deploy cannot silently
start staging proposals in every company at once. No CRON_SECRET: a run is an actor, its JSON summary the return
value. Each company runs in its own session and transaction, so one company's failure neither stops nor undoes the
rest.
"""

import uuid
from typing import Any
from uuid import UUID

from api.common.cron_context import CronContext, CronItemContext, with_cron_context
from api.common.db import DBContext, set_session_context
from api.expenses.receipt_hunt import hunt
from api.settings import settings
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

RECEIPT_HUNT_OPERATION = "cron.receipt_hunt"


async def run_receipt_hunt(ctx: CronContext) -> dict[str, Any]:
  """One nightly run over the allowlisted companies; every proposal of the run shares its run id."""
  company_ids = hunt.resolve_allowlist(settings.RECEIPT_HUNT_COMPANY_IDS)
  if not company_ids:
    ctx.log.info("receipt hunt skipped: no companies allowlisted")
    return {"success": True, "skipped": True, "reason": "RECEIPT_HUNT_COMPANY_IDS is empty", "total": 0}

  run_id = str(uuid.uuid4())
  ctx.log.info("receipt hunt starting", companyCount=len(company_ids), runId=run_id)
  results: list[dict[str, Any]] = []

  async def run(company_id: str, item_ctx: CronItemContext) -> None:
    try:
      async with AsyncSessionMaker() as session:
        await set_session_context(session, DBContext(company_id=UUID(company_id), actor_type="cron", actor_label=RECEIPT_HUNT_OPERATION))
        result = await hunt.hunt_company(session, company_id, run_id)
        await session.commit()
      results.append({"companyId": result["companyId"], "candidates": result["candidates"], "poolSize": result["poolSize"], "proposed": result["proposed"]})
      if result.get("skippedNoOwner"):
        item_ctx.log.warning("receipt hunt found proposals but the company has no members", companyId=company_id)
    except Exception as error:
      item_ctx.log.exception("receipt hunt failed for company", companyId=company_id, error=str(error))
      raise

  summary = await ctx.for_each("company", company_ids, run)
  proposed = sum(r["proposed"] for r in results)
  ctx.log.info("receipt hunt summary", runId=run_id, total=summary.total, succeeded=summary.succeeded, failed=summary.failed, proposed=proposed)
  return {
    "success": True,
    "runId": run_id,
    "total": summary.total,
    "succeeded": summary.succeeded,
    "failed": summary.failed,
    "failures": summary.failures,
    "proposed": proposed,
    "results": results,
  }


@actor(actor_name="expenses.receipt_hunt", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("30 5 * * *"))
async def expenses_receipt_hunt() -> None:
  await with_cron_context(RECEIPT_HUNT_OPERATION)(run_receipt_hunt)()
