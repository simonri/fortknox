"""The digital mailboxes' job (port of src/app/api/digital-mailboxes/cron/route.ts, PLAN 4.5).

`notifications.digital_mailboxes` (3-59/10 * * * *) reads every connected Kivra and Billo mailbox into the Inkorg: pending Kivra
connections are looked up, active ones read since their receive_since, each document filed once (the arrival is the key). The
provider webhooks make arrival prompt; this pass makes it certain. Then it asks the provider about sender access requests that wait
for it (a company already sending through another service): an accepted one switches sending on. A no-op when no provider is
configured. Never retried, as Vercel's cron was not: the next run finds the work again.
"""

import time
from typing import Any

from api.common.cron_context import CronContext, with_cron_context
from api.common.db import DBContext, db_context
from api.notifications.digital_mailboxes import connect, sweep
from api.notifications.digital_mailboxes.http import DIGITAL_MAILBOX_TIMEOUT_MS
from api.worker import AsyncSessionMaker, TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

_OPERATION = "cron.digital_mailboxes"
_MAX_DURATION_MS = 300_000
# Kept free at the end of the run: a sender request check that has started (a token, then a request) runs to its timeout.
_SENDER_CHECK_MARGIN_MS = 2 * DIGITAL_MAILBOX_TIMEOUT_MS + 5_000


def _now_ms() -> float:
  return time.time() * 1000


def _errors(errors: list[dict[str, Any]]) -> dict[str, Any]:
  return {
    "errorCount": len(errors),
    "errors": [{"companyId": e["companyId"], "provider": e["provider"], "reason": e["reason"][:200]} for e in errors],
  }


@with_cron_context(_OPERATION)
async def run_digital_mailboxes_cron(ctx: CronContext) -> dict[str, Any]:
  with db_context(DBContext(actor_type="cron", actor_label=_OPERATION)):
    async with AsyncSessionMaker() as session:
      swept = await sweep.sweep_digital_mailboxes(session, log=ctx.log)
      await session.commit()
      if swept["errors"]:
        ctx.log.warning("digital mailbox sweep left connections to retry", **_errors(swept["errors"]))
      summary = {**swept, "errors": len(swept["errors"])}
      ctx.log.info("digital mailbox sweep complete", **summary)

      # What the sweep left of the run: requests not reached wait for the next one.
      budget_ms = ctx.started_at + _MAX_DURATION_MS - _SENDER_CHECK_MARGIN_MS - _now_ms()
      senders = await connect.check_pending_sender_requests(session, log=ctx.log, budget_ms=budget_ms)
      await session.commit()
      if senders["errors"]:
        ctx.log.warning("digital mailbox sender requests left to ask about again", **_errors(senders["errors"]))
      sender_summary = {**senders, "errors": len(senders["errors"])}
      if senders["checked"] > 0 or senders["deferred"] > 0:
        ctx.log.info("digital mailbox sender requests checked", **sender_summary)
  return {**summary, "sender_requests": sender_summary}


@actor(
  actor_name="notifications.digital_mailboxes",
  priority=TaskPriority.LOW,
  time_limit=_MAX_DURATION_MS,
  max_retries=0,
  cron_trigger=crontab_trigger("3-59/10 * * * *"),
)
async def digital_mailboxes() -> None:
  await run_digital_mailboxes_cron()
