"""`webshop_orders.pos_sales` (25 * * * *): the point-of-sale fetch, port of src/app/api/pos-sales/cron/route.ts. It fetches the
closed business days of every active POS connection whose next run is due (the morning after each day, catch-up runs hourly while
days are missing, backoff after failures; pos_sync). Each connection is leased for the run, so this and a person's "Hämta" never
call the provider for the same venue at once. Nothing is booked. Not retried, as Vercel's crons were not.

`webshop_orders.pos_first_fetch` is no cron: connecting a venue enqueues it.
"""

import time
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import PendingRollbackError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.cron_context import CronContext, CronItemContext, with_cron_context
from api.common.db import DBContext, db_context
from api.logging import Logger
from api.webshop_orders import pos_connect_client, pos_sync
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

log: Logger = structlog.get_logger("pos-sales.jobs")

TIME_BUDGET_MS = 200_000
"""No day is fetched later than this into the run. One day can wait 65 s at Connect, so the last one started still ends well
inside the actor's time limit."""
BATCH = 200
_CRON_TIME_LIMIT_MS = 300_000


async def _end_transaction(session: AsyncSession) -> None:
  """Keep what a sync wrote, on failure too, as Accounted's separate writes were kept."""
  try:
    await session.commit()
  except PendingRollbackError:
    await session.rollback()


async def fetch_due_connections(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  # Without a connector key the capability does not exist on this installation.
  if not pos_connect_client.is_pos_connect_configured():
    return {"success": True, "skipped": True, "reason": "no connector key"}
  deadline_ms = ctx.started_at + TIME_BUDGET_MS
  due = await session.execute(
    text("SELECT id FROM pos_connections WHERE status = 'active' AND next_run_at <= now() ORDER BY next_run_at LIMIT :batch"), {"batch": BATCH}
  )
  connection_ids: list[UUID] = list(due.scalars())

  results: list[pos_sync.PosSyncResult] = []
  deferred = 0

  async def fetch(connection_id: UUID, item: CronItemContext) -> None:
    nonlocal deferred
    if time.time() * 1000 >= deadline_ms:
      deferred += 1
      return
    try:
      results.append(await pos_sync.sync_pos_connection(session, connection_id, log=item.log, deadline_ms=deadline_ms))
    finally:
      await _end_transaction(session)

  summary = await ctx.for_each("pos_connection", connection_ids, fetch)
  counts = {
    "connections": len(connection_ids),
    "fetched": sum(len(result.fetched) for result in results),
    "failed": sum(1 for result in results if result.status == "failed"),
    "deferred": deferred,
    # Connections the budget stopped between two days; they run again next hour.
    "stoppedEarly": sum(1 for result in results if result.stopped_early),
  }
  ctx.log.info("pos sales summary", **counts)
  return {"success": True, **counts, "errors": summary.failed}


@with_cron_context("cron.pos_sales")
async def run_pos_sales_cron(ctx: CronContext) -> dict[str, Any]:
  with db_context(DBContext(actor_type="cron", actor_label="cron.pos_sales")):
    async with AsyncSessionMaker() as session:
      return await fetch_due_connections(session, ctx)


@actor(
  actor_name="webshop_orders.pos_sales",
  priority=TaskPriority.LOW,
  max_retries=0,
  time_limit=_CRON_TIME_LIMIT_MS,
  cron_trigger=crontab_trigger("25 * * * *"),
)
async def pos_sales() -> dict[str, Any]:
  return await run_pos_sales_cron()


async def run_first_fetch(session: AsyncSession, connection_id: str) -> None:
  try:
    await pos_sync.sync_pos_connection(session, connection_id, log=log)
  except Exception as err:
    log.error("first pos fetch after connect failed", error=repr(err), connectionId=connection_id)  # noqa: TRY400
  await _end_transaction(session)


@actor(actor_name="webshop_orders.pos_first_fetch", priority=TaskPriority.HIGH, max_retries=0, time_limit=_CRON_TIME_LIMIT_MS)
async def pos_first_fetch(connection_id: str) -> None:
  with db_context(DBContext(actor_type="system", actor_label="webshop_orders.pos_first_fetch")):
    async with AsyncSessionMaker() as session:
      await run_first_fetch(session, connection_id)
