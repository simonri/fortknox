"""The WhatsApp channel's jobs (PLAN 4.5).

The webhook's rows are processed by `whatsapp.process_inbound`, sent once its transaction has committed (Accounted ran them after the
response, on the same function). The `whatsapp.list_question_*` jobs say in the chat what an event of the question list asks for, likewise
once the event's transaction has committed.

The crons replace the routes under src/app/api/extensions/whatsapp-inbox/**/cron. Both are skipped where the whatsapp-inbox extension is
not enabled.

- `whatsapp.inbox_sweep` (* * * * *): crash recovery. Re-claims stuck message rows, sends combined acks whose deferred
  worker died, expires 48h questions and 8h company pins. Overlap with a slow previous run is safe: every mutation is a
  guarded claim (processing_status / pending_ack).
- `whatsapp.inbox_retention` (15 4 * * *): the retention table of the record of processing activities
  (whatsapp.receipt_intake). Receipts themselves are 7-year WORM under BFL and are never touched. Overlap is safe: every
  predicate only matches rows still carrying the data.

No retries, as Vercel's crons and the deferred run had none: the next scheduled run finds the work again.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.ai import with_ai_deadline
from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.whatsapp import list_question, list_question_offers, list_question_replies, process_inbound, retention, sweep
from api.whatsapp.company_question import CompanyChoiceVia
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
# The webhook route's maxDuration, which bounded the deferred run.
_PROCESS_TIME_LIMIT_MS = 800_000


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


@asynccontextmanager
async def _channel_session() -> AsyncIterator[AsyncSession]:
  with db_context(DBContext(actor_type="system", actor_label="whatsapp-inbound")):
    async with AsyncSessionMaker() as session:
      yield session
      await session.commit()


# Medium: a burst's ack waits up to 15 seconds in here, which must not hold the high-priority queue.
@actor(actor_name=process_inbound.PROCESS_ACTOR, priority=TaskPriority.MEDIUM, time_limit=_PROCESS_TIME_LIMIT_MS, max_retries=0)
async def process_inbound_rows(message_ids: list[str], company_selected_via: CompanyChoiceVia | None = None) -> None:
  async with _channel_session() as session:
    await process_inbound.run_inbound_processing(session, [UUID(message_id) for message_id in message_ids], company_selected_via=company_selected_via)


@actor(actor_name=list_question.LIST_QUESTION_FILED, priority=TaskPriority.MEDIUM, max_retries=0)
async def list_question_filed(company_id: str, question_id: str) -> None:
  async with _channel_session() as session:
    await list_question_offers.offer_filed_list_question(session, company_id=company_id, question_id=question_id)


@actor(actor_name=list_question.LIST_QUESTION_SETTLED, priority=TaskPriority.MEDIUM, max_retries=0)
async def list_question_settled(company_id: str, question_id: str) -> None:
  async with _channel_session() as session:
    await list_question_replies.settle_list_question(session, company_id=company_id, question_id=question_id)


@actor(actor_name=list_question.LIST_QUESTION_PREPARED, priority=TaskPriority.MEDIUM, max_retries=0)
async def list_question_prepared(company_id: str, question_id: str, operation_id: str) -> None:
  async with _channel_session() as session:
    await list_question_replies.tell_list_prepared(session, company_id=company_id, question_id=question_id, operation_id=operation_id)


@actor(actor_name="whatsapp.inbox_sweep", priority=TaskPriority.LOW, max_retries=0, cron_trigger=crontab_trigger("* * * * *"))
async def inbox_sweep() -> None:
  await run_sweep_cron()


@actor(actor_name="whatsapp.inbox_retention", priority=TaskPriority.LOW, max_retries=0, cron_trigger=crontab_trigger("15 4 * * *"))
async def inbox_retention() -> None:
  await run_retention_cron()
