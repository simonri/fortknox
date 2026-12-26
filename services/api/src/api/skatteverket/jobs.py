"""The Skatteverket crons (PLAN 4.5), Dramatiq actors replacing the routes under src/app/api/extensions/skatteverket/**/cron.

- `skatteverket.ombud_sync` (50 * * * *): which companies have appointed the platform as ombud (ombud_sync.py).
- `skatteverket.agi_kvittenser` (*/15 * * * *): the kvittens of every signed AGI (agi_kvittens_cron.py).
- `skatteverket.vat_kvittenser` (30 */2 * * *): the kvittens of every signed VAT return (vat_kvittens_cron.py).
- `skatteverket.skattekonto_sync` (0 * * * *): every connected company's skattekonto (skattekonto_sync_cron.py).

`skatteverket.post_connect_refresh` is no cron: the OAuth callback enqueues it once a connection is stored (post_connect_refresh.py).

No CRON_SECRET and no maxDuration: a run is an actor and its JSON summary the return value. A run is not retried, as Vercel's
crons were not: the next scheduled one asks Skatteverket again."""

from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.skatteverket.agi_kvittens_cron import run_agi_kvittens_cron
from api.skatteverket.ombud_sync import run_ombud_sync
from api.skatteverket.post_connect_refresh import run_post_connect_refresh
from api.skatteverket.skattekonto_sync_cron import run_skattekonto_sync
from api.skatteverket.vat_kvittens_cron import run_vat_kvittens_cron
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger


async def _run(operation: str, run: Callable[[AsyncSession, CronContext], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
  @with_cron_context(operation, require_extension="skatteverket")
  async def wrapped(ctx: CronContext) -> dict[str, Any]:
    with db_context(DBContext(actor_type="cron", actor_label=operation)):
      async with AsyncSessionMaker() as session:
        result = await run(session, ctx)
        await session.commit()
        return result

  return await wrapped()


async def run_ombud_sync_cron() -> dict[str, Any]:
  return await _run("cron.skatteverket_ombud_sync", run_ombud_sync)


@actor(actor_name="skatteverket.ombud_sync", priority=TaskPriority.LOW, max_retries=0, cron_trigger=crontab_trigger("50 * * * *"))
async def ombud_sync() -> dict[str, Any]:
  return await run_ombud_sync_cron()


async def run_agi_kvittenser() -> dict[str, Any]:
  return await _run("cron.skatteverket_agi_kvittenser", run_agi_kvittens_cron)


@actor(actor_name="skatteverket.agi_kvittenser", priority=TaskPriority.LOW, max_retries=0, cron_trigger=crontab_trigger("*/15 * * * *"))
async def agi_kvittenser() -> dict[str, Any]:
  return await run_agi_kvittenser()


async def run_vat_kvittenser() -> dict[str, Any]:
  return await _run("cron.skatteverket_vat_kvittenser", run_vat_kvittens_cron)


@actor(actor_name="skatteverket.vat_kvittenser", priority=TaskPriority.LOW, max_retries=0, cron_trigger=crontab_trigger("30 */2 * * *"))
async def vat_kvittenser() -> dict[str, Any]:
  return await run_vat_kvittenser()


@with_cron_context("cron.skatteverket_skattekonto_sync", require_extension="skatteverket")
async def run_skattekonto_sync_cron(ctx: CronContext) -> dict[str, Any]:
  with db_context(DBContext(actor_type="cron", actor_label="cron.skatteverket_skattekonto_sync")):
    # Each company's sync runs on a session of its own.
    return await run_skattekonto_sync(lambda: AsyncSessionMaker(), ctx)


@actor(actor_name="skatteverket.skattekonto_sync", priority=TaskPriority.LOW, max_retries=0, cron_trigger=crontab_trigger("0 * * * *"))
async def skattekonto_sync() -> dict[str, Any]:
  return await run_skattekonto_sync_cron()


async def refresh_after_connect(user_id: str, company_id: str) -> dict[str, bool | int]:
  with db_context(DBContext(actor_type="system", actor_label="skatteverket.post_connect_refresh")):
    async with AsyncSessionMaker() as session:
      result = await run_post_connect_refresh(session, user_id, company_id)
      await session.commit()
      return result


@actor(actor_name="skatteverket.post_connect_refresh", priority=TaskPriority.HIGH, max_retries=0)
async def post_connect_refresh(user_id: str, company_id: str) -> dict[str, bool | int]:
  return await refresh_after_connect(user_id, company_id)
