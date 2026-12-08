"""The companies module's crons (PLAN 4.5): the system booking-template sync and the permission shadow log sweep; and
the permission shadow's write after the response.

The system booking-template sync (replaces GET /api/settings/booking-templates/sync/cron).

Daily at 04:30 UTC (Vercel's `30 4 * * *`): reconciles the system booking templates with `packs/*.yaml`. The packs
ship with the deploy, so a template edit is a file change plus a deploy. Idempotent: a database already matching the
packs writes nothing. A cron rather than boot-time work, so a bad catalogue is reported once a day, not re-applied on
every start. System templates belong to no company, so the run has no company context.

The route answered 500 when the catalogue was invalid (syncSystemPacks writes nothing then, the previous state
stands); the actor raises instead, so the worker records the failed run. Accounted's other 500, a missing Supabase
service configuration, has no counterpart: the worker always has its database.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import service as bookkeeping
from api.common.cron_context import CronContext, with_cron_context
from api.common.logger import create_logger
from api.companies.member_permissions import shadow_writer
from api.models.platform import PermissionShadowLog
from api.worker import AsyncSessionMaker, CronTrigger, TaskPriority, actor

shadow_log = create_logger("permissions/shadow")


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


# ── The permission shadow log sweep (replaces GET /api/permissions/shadow-log/cleanup/cron) ────────────────────

SHADOW_LOG_RETENTION_DAYS = 7
"""The window the permission shadow (lib/permissions/shadow.ts) is read over. Retention is declared in the record of
processing activities (id: permissions.shadow_log)."""


@dataclass(frozen=True, slots=True)
class ShadowLogCleanupSummary:
  deleted: int
  cutoff: datetime


async def delete_shadow_log_before(session: AsyncSession, cutoff: datetime) -> int:
  """Deletes the permission_shadow_log rows created before `cutoff`; the number deleted. Cross-company by design: the
  cron's session has no company scope."""
  result = await session.execute(delete(PermissionShadowLog).where(PermissionShadowLog.created_at < cutoff))
  return int(getattr(result, "rowcount", 0) or 0)


@with_cron_context("cron.permission_shadow_log_cleanup")
async def cleanup_permission_shadow_log(ctx: CronContext) -> ShadowLogCleanupSummary:
  """Deletes the rows older than SHADOW_LOG_RETENTION_DAYS. The route answered {success, deleted}, or the error
  envelope when the delete failed; the actor returns the summary or raises, so the worker records a failed run."""
  cutoff = datetime.now(UTC) - timedelta(days=SHADOW_LOG_RETENTION_DAYS)
  async with AsyncSessionMaker() as session:
    try:
      deleted = await delete_shadow_log_before(session, cutoff)
    except Exception as error:
      ctx.log.exception("permission shadow log cleanup failed", error=repr(error))
      raise
    await session.commit()
  ctx.log.info("permission shadow log cleanup summary", deleted=deleted, cutoff=cutoff.isoformat())
  return ShadowLogCleanupSummary(deleted=deleted, cutoff=cutoff)


@actor(
  actor_name="permissions.shadow_log_cleanup",
  priority=TaskPriority.LOW,
  cron_trigger=CronTrigger.from_crontab("15 2 * * *", timezone=UTC),
)
async def permissions_shadow_log_cleanup() -> None:
  await cleanup_permission_shadow_log()


# -- The permission shadow's write after the response (api.companies.member_permissions.shadow) ------------------------


@actor(actor_name=shadow_writer.SHADOW_INSERT_ACTOR, priority=TaskPriority.LOW, max_retries=0)
async def permissions_shadow_insert(row: shadow_writer.ShadowRow) -> None:
  """One disagreement's row, written once the request that observed it has answered (the TS's after()). A failure only
  warns, as the TS's guarded write did: the shadow never fails anything."""
  try:
    await shadow_writer.insert_shadow_row(row)
  except Exception as err:
    shadow_log.warn("permission shadow write failed", {"error": str(err)})
