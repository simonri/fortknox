"""`company_lookup.tic_budget` (20 6 * * *, UTC): the daily read of the TIC Lens budget (port of
src/app/api/extensions/tic/budget/cron/route.ts, PLAN 4.5).

It costs no Lens call: TIC's free health endpoint for the quota TIC counts, the external_call_budget rows for the calls we counted. It
returns both and their difference, which the run ledger keeps, and logs an alert when the quota runs low or TIC counts noticeably more than
we spent (another client of the proxy, or a path around the budget)."""

from typing import Final

from api.common.cron_context import CronContext, with_cron_context
from api.company_lookup.tic_budget.status import TicBudgetStatus, read_tic_budget_status
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

# Alert when TIC's remaining quota falls below this share of its limit.
_LOW_REMAINING_SHARE: Final = 0.1
# Alert when TIC counts this many more calls than the budget did.
_UNATTRIBUTED_ALERT: Final = 100
_TIME_LIMIT_MS: Final = 300_000


@with_cron_context("cron.tic_budget", require_extension="tic")
async def run_tic_budget_cron(ctx: CronContext) -> TicBudgetStatus:
  async with AsyncSessionMaker() as session:
    status = await read_tic_budget_status(session)
  upstream = status["upstream"]
  limit = upstream["rateLimit"] if upstream else None
  remaining = upstream["rateLimitRemaining"] if upstream else None
  unattributed = status["unattributed"]
  local_total = status["local"]["total"] if status["local"] else None

  if upstream and limit and remaining is not None and remaining < limit * _LOW_REMAINING_SHARE:
    ctx.log.warning("tic quota low", alert=True, remaining=remaining, limit=limit, reset=upstream["rateLimitReset"])
  if unattributed is not None and unattributed >= _UNATTRIBUTED_ALERT:
    ctx.log.warning("tic calls not counted by the budget", alert=True, unattributed=unattributed, localTotal=local_total)
  if status["configured"] and upstream is None:
    ctx.log.warning("tic health endpoint unreadable")

  ctx.log.info("tic budget status", cycleStart=status["cycleStart"], localTotal=local_total, remaining=remaining, unattributed=unattributed)
  return status


@actor(
  actor_name="company_lookup.tic_budget",
  priority=TaskPriority.LOW,
  cron_trigger=crontab_trigger("20 6 * * *"),
  time_limit=_TIME_LIMIT_MS,
  max_retries=0,
)
async def tic_budget() -> TicBudgetStatus:
  return await run_tic_budget_cron()
