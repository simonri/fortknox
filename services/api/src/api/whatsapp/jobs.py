"""The WhatsApp channel's crons (PLAN 4.5), Dramatiq actors replacing the routes under
src/app/api/extensions/whatsapp-inbox/**/cron. Both are skipped where the whatsapp-inbox extension is not enabled.

- `whatsapp.inbox_sweep` (* * * * *): crash recovery. Re-claims stuck message rows, sends combined acks whose deferred
  worker died, expires 48h questions and 8h company pins. Overlap with a slow previous run is safe: every mutation is a
  guarded claim (processing_status / pending_ack).
- `whatsapp.inbox_retention` (15 4 * * *): the retention table of the record of processing activities
  (whatsapp.receipt_intake). Receipts themselves are 7-year WORM under BFL and are never touched. Overlap is safe: every
  predicate only matches rows still carrying the data.

No retries, as Vercel's crons had none: the next scheduled run finds the work again.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.ai import with_ai_deadline
from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.whatsapp import retention, sweep
from api.whatsapp.retention import RetentionSummary
from api.whatsapp.sweep import SweepSummary
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

# No message, ack or drain is started past this point, counted from the run's start. What a message may still need before
# the model is asked (mark read 10 s, media lookup 10 s, download 30 s) fits between here and _MODEL_STOP_MS.
_TIME_BUDGET_MS = 200_000
# No model call is still open past this point: a reading has 250 s of its own, more than a message started late has left.
# Cut here it counts as the provider being unavailable, which the inbox reads again later, and the 30 s after it are for
# recording the outcome within the job's 300 s.
_MODEL_STOP_MS = 270_000


class SweepPassFailed(Exception):
  """A pass that could not read its work is a run that did not do its job (Accounted answered 500 with this code and the
  summary): the channel's crash recovery is not running, and a finished run would say it is."""

  code = "SWEEP_PASS_FAILED"

  def __init__(self, data: SweepSummary) -> None:
    super().__init__(f"WhatsApp sweep: {', '.join(data['failedPasses'])} failed")
    self.data = data


async def _run[T](operation: str, run: Callable[[AsyncSession, CronContext], Awaitable[T]]) -> T | dict[str, Any]:
  @with_cron_context(operation, require_extension="whatsapp-inbox")
  async def wrapped(ctx: CronContext) -> T:
    with db_context(DBContext(actor_type="cron", actor_label=operation)):
      async with AsyncSessionMaker() as session:
        result = await run(session, ctx)
        await session.commit()
        return result

  return await wrapped()


async def run_sweep_cron() -> SweepSummary | dict[str, Any]:
  async def run(session: AsyncSession, ctx: CronContext) -> SweepSummary:
    summary = await with_ai_deadline(ctx.started_at + _MODEL_STOP_MS, lambda: sweep.run_sweep(session, deadline_at=ctx.started_at + _TIME_BUDGET_MS))
    ctx.log.info("whatsapp sweep complete", **summary)
    if summary["failedPasses"]:
      # What the other passes did is kept.
      await session.commit()
      raise SweepPassFailed(summary)
    return summary

  return await _run("cron.whatsapp_sweep", run)


async def run_retention_cron() -> RetentionSummary | dict[str, Any]:
  async def run(session: AsyncSession, ctx: CronContext) -> RetentionSummary:
    summary = await retention.run_retention(session)
    ctx.log.info("whatsapp retention complete", **summary)
    return summary

  return await _run("cron.whatsapp_retention", run)


@actor(actor_name="whatsapp.inbox_sweep", priority=TaskPriority.LOW, max_retries=0, cron_trigger=crontab_trigger("* * * * *"))
async def inbox_sweep() -> None:
  await run_sweep_cron()


@actor(actor_name="whatsapp.inbox_retention", priority=TaskPriority.LOW, max_retries=0, cron_trigger=crontab_trigger("15 4 * * *"))
async def inbox_retention() -> None:
  await run_retention_cron()
