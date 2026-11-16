"""The system booking-template sync cron (replaces GET /api/settings/booking-templates/sync/cron, PLAN 4.5).

Daily at 04:30 UTC (Vercel's `30 4 * * *`): reconciles the system booking templates with `packs/*.yaml`. The packs
ship with the deploy, so a template edit is a file change plus a deploy. Idempotent: a database already matching the
packs writes nothing. A cron rather than boot-time work, so a bad catalogue is reported once a day, not re-applied on
every start. System templates belong to no company, so the run has no company context.

The route answered 500 when the catalogue was invalid (syncSystemPacks writes nothing then, the previous state
stands); the actor raises instead, so the worker records the failed run. Accounted's other 500, a missing Supabase
service configuration, has no counterpart: the worker always has its database.
"""

from dataclasses import dataclass
from datetime import UTC

from api.bookkeeping import service as bookkeeping
from api.common.cron_context import CronContext, with_cron_context
from api.worker import AsyncSessionMaker, CronTrigger, TaskPriority, actor


class PackCatalogueInvalid(Exception):
  """The pack catalogue failed to load; nothing was written."""

  def __init__(self, errors: list[str]) -> None:
    super().__init__(f"Pack catalogue invalid: {errors}")
    self.errors = errors


@dataclass(frozen=True, slots=True)
class PackSyncSummary:
  """The route's `data`: counts per outcome and the retired slugs, so a retirement is never silent."""

  inserted: int
  updated: int
  unchanged: int
  retired: int
  retired_slugs: list[str]


@with_cron_context("cron.booking_templates_sync")
async def sync_booking_templates(ctx: CronContext) -> PackSyncSummary:
  async with AsyncSessionMaker() as session:
    result = await bookkeeping.sync_system_packs(session)
    if result.errors:
      ctx.log.error("pack sync aborted: catalogue invalid", errors=result.errors)
      raise PackCatalogueInvalid(result.errors)
    await session.commit()
  summary = PackSyncSummary(
    inserted=len(result.inserted),
    updated=len(result.updated),
    unchanged=len(result.unchanged),
    retired=len(result.retired),
    retired_slugs=result.retired,
  )
  ctx.log.info("pack sync summary", inserted=summary.inserted, updated=summary.updated, unchanged=summary.unchanged, retired_slugs=summary.retired_slugs)
  return summary


@actor(
  actor_name="booking_templates.sync",
  priority=TaskPriority.LOW,
  cron_trigger=CronTrigger.from_crontab("30 4 * * *", timezone=UTC),
)
async def booking_templates_sync() -> None:
  await sync_booking_templates()
