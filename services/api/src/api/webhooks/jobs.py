"""Webhook delivery jobs.

- `webhooks.dispatch`: the per-minute dispatch cron (replaces GET /api/webhooks/dispatch/cron, PLAN 4.5). Due ownership
  handshakes run first (a handful per tick, in parallel), so deliveries withheld for an endpoint that just verified go
  out the same tick; then one dispatch cycle of up to 50 deliveries. Its time limit (300 s, the route's maxDuration)
  stays comfortably above the dispatcher's 120 s cycle budget, so the budget can hand back unattempted claims before
  the run is killed. Overlapping runs are safe: claims are SKIP LOCKED and every attempt re-checks ownership.
- `webhooks.dispatch_kick`: one emit-triggered cycle of KICK_BATCH_SIZE deliveries (api.webhooks.dispatch_kick).
- `webhooks.digital_mailbox_document`: files one document a Billo or Kivra callback announced, after the response
  (api.webhooks.mailbox_endpoints; the TS's after()). Never retried: the digital-mailbox sweep files what is left.
"""

from datetime import UTC
from typing import Any

from api.common.cron_context import CronContext, with_cron_context
from api.common.logger import create_logger
from api.webhooks import dispatcher, mailbox_endpoints, verification
from api.webhooks.dispatch_kick import KICK_ACTOR, KICK_BATCH_SIZE
from api.worker import AsyncSessionMaker, CronTrigger, TaskPriority, actor

log = create_logger("webhooks/dispatch-kick")

DISPATCH_TIME_LIMIT_MS = 300_000


@with_cron_context("cron.webhook_dispatch")
async def _webhook_dispatch(ctx: CronContext) -> dict[str, Any]:
  async with AsyncSessionMaker() as session:
    verified = await verification.run_due_verifications(session)
    summary = await dispatcher.dispatch_due_deliveries(session)
    await session.commit()
  ctx.log.info(
    "webhook dispatch cycle complete",
    picked=summary.picked,
    delivered=summary.delivered,
    failed=summary.failed,
    dead=summary.dead,
    skipped=summary.skipped,
    released=summary.released,
    withheld=summary.withheld,
    # The sweep's own outcome. recoveredDead > 0 means this tick took deliveries to the terminal, immutable 'dead'
    # state: alertable.
    recovered=summary.recovered,
    recoveredDead=summary.recovered_dead,
    verificationPicked=verified.picked,
    verificationVerified=verified.verified,
    verificationFailed=verified.failed,
  )
  return {"data": {**summary.to_dict(), "verification": verified.to_dict()}}


@actor(
  actor_name="webhooks.dispatch",
  priority=TaskPriority.MEDIUM,
  cron_trigger=CronTrigger.from_crontab("* * * * *", timezone=UTC),
  time_limit=DISPATCH_TIME_LIMIT_MS,
  max_retries=0,
)
async def webhook_dispatch() -> None:
  await _webhook_dispatch()


@actor(actor_name=KICK_ACTOR, priority=TaskPriority.HIGH, time_limit=DISPATCH_TIME_LIMIT_MS, max_retries=0)
async def webhook_dispatch_kick() -> None:
  try:
    async with AsyncSessionMaker() as session:
      await dispatcher.dispatch_due_deliveries(session, batch_size=KICK_BATCH_SIZE)
      await session.commit()
  except Exception as err:
    # The cron retries every one of these rows: a failed kick is latency, never a lost delivery.
    log.warn("emit-triggered webhook dispatch failed; cron will retry", {"error": str(err)})


@actor(actor_name=mailbox_endpoints.DOCUMENT_ACTOR, priority=TaskPriority.HIGH, max_retries=0)
async def digital_mailbox_document(provider: str, lookup: dict[str, str | None], ref: str, fields: dict[str, Any]) -> None:
  async with AsyncSessionMaker() as session:
    await mailbox_endpoints.file_received_document(session, provider, lookup, ref, fields)
    await session.commit()
