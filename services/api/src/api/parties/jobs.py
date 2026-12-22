"""Parties' worker jobs.

The vendor-logo cron (replaces GET /api/vendor-logos/cron, parties.api.04), hourly at :20 UTC: fetches vendor icons from
the vendors' own websites, once per domain, into the public logos bucket (api.parties.vendor_logos). Off until
FORTKNOX_VENDOR_LOGOS_FETCH is true: then each run fetches at most 50 due domains, four at a time. Collecting new domains
reads a year of suppliers, inbox documents and bank texts across every company, so it runs once a day (the 03 UTC run)
and on the first run, not every hour. Logs and answers counts only.

The counterpart resolver cron (replaces GET /api/parties/resolver/cron, PLAN 4.5; port of
src/app/api/parties/resolver/cron/route.ts, parties.api.01).

Daily at 05:45 UTC (Vercel's `45 5 * * *`): names the counterpart behind every new bank string, per company, after the
05:00 bank sync and before people open the app. Writes only alias rows, a display-time overlay; nothing in the ledger
or the transactions changes. FORTKNOX_COUNTERPARTY_RESOLVER_MODE=off is the kill switch.

The route answered 500 `{success: false, failed: true}` when the company listing failed; the actor raises instead, so
the worker records the failed run (the accrual cron's precedent). Its summary is the actor's return value and its last
log line. The route's CRON_SECRET check is gone with the HTTP route.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text

from api.common.cron_context import CronContext, CronFailure, CronItemContext, with_cron_context
from api.common.db import DBContext, set_session_context
from api.common.port_stub import PortStub
from api.parties.resolver import run as resolver
from api.parties.vendor_logos import run as vendor_logos_run
from api.parties.vendor_logos.flag import vendor_logos_fetch_enabled
from api.worker import AsyncSessionMaker, CronTrigger, TaskPriority, actor

ACTIVE_WINDOW_DAYS = 30


@dataclass(slots=True)
class ResolverCronSummary:
  success: bool
  total: int = 0
  succeeded: int = 0
  failed: int = 0
  skipped: bool = False
  reason: str | None = None
  strings: int = 0
  planned: int = 0
  written: int = 0
  model_lines: int = 0
  model_failed: int = 0
  promoted: int = 0
  failures: list[CronFailure] = field(default_factory=list)

  def to_dict(self) -> dict[str, Any]:
    if self.skipped:
      return {"success": True, "skipped": True, "reason": self.reason, "total": 0}
    return {
      "success": self.success,
      "total": self.total,
      "succeeded": self.succeeded,
      "failed": self.failed,
      "strings": self.strings,
      "planned": self.planned,
      "written": self.written,
      "modelLines": self.model_lines,
      "modelFailed": self.model_failed,
      "promoted": self.promoted,
    }


async def active_company_ids() -> list[UUID]:
  """Every company with a transaction in the last 30 days, in the id order of its first one (the TS paged
  `.select('company_id').gte('date', since).order('id')` and deduplicated). A cross-company read, so raw SQL outside
  the request scope."""
  since = (datetime.now(UTC) - timedelta(days=ACTIVE_WINDOW_DAYS)).date().isoformat()
  async with AsyncSessionMaker() as session:
    rows = (
      await session.execute(
        text("""
          SELECT company_id FROM transactions
          WHERE date >= CAST(CAST(:since AS text) AS date) AND company_id IS NOT NULL
          GROUP BY company_id ORDER BY min(CAST(id AS text))
        """),
        {"since": since},
      )
    ).scalars()
    return list(rows)


@with_cron_context("cron.counterparty_resolver")
async def resolve_counterparts(ctx: CronContext) -> ResolverCronSummary:
  if resolver.resolver_mode() == "off":
    ctx.log.info("counterparty resolver skipped: mode off")
    return ResolverCronSummary(success=True, skipped=True, reason="COUNTERPARTY_RESOLVER_MODE=off")

  try:
    company_ids = await active_company_ids()
  except Exception:
    ctx.log.exception("counterparty resolver could not list active companies")
    raise

  results: list[resolver.RunSummary] = []

  async def run(company_id: UUID, item_ctx: CronItemContext) -> None:
    try:
      async with AsyncSessionMaker() as session:
        await set_session_context(session, DBContext(company_id=company_id, actor_type="cron"))
        results.append(await resolver.resolve_company_counterparts(session, company_id))
        await session.commit()
    except Exception:
      item_ctx.log.exception("counterparty resolver failed for company", companyId=str(company_id))
      raise

  summary = await ctx.for_each("company", company_ids, run)
  out = ResolverCronSummary(
    success=True,
    total=summary.total,
    succeeded=summary.succeeded,
    failed=summary.failed,
    failures=summary.failures,
    strings=sum(r.strings for r in results),
    planned=sum(r.planned for r in results),
    written=sum(r.written for r in results),
    model_lines=sum(r.model_lines for r in results),
    model_failed=sum(r.model_failed for r in results),
    promoted=sum(r.promoted for r in results),
  )
  ctx.log.info("counterparty resolver summary", **{k: v for k, v in out.to_dict().items() if k != "success"})
  return out


@actor(actor_name="parties.resolver", priority=TaskPriority.LOW, cron_trigger=CronTrigger.from_crontab("45 5 * * *", timezone=UTC))
async def parties_resolver() -> None:
  await resolve_counterparts()


VENDOR_LOGOS_TIME_LIMIT_MS = 300_000
VENDOR_LOGOS_COLLECT_HOUR_UTC = 3


@with_cron_context("cron.vendor_logos")
async def fetch_vendor_logos(ctx: CronContext) -> dict[str, Any]:
  if not vendor_logos_fetch_enabled():
    ctx.log.info("vendor logos skipped: VENDOR_LOGOS_FETCH off")
    return {"success": True, "skipped": True, "reason": "VENDOR_LOGOS_FETCH off"}

  try:
    async with AsyncSessionMaker() as session:
      count = (await session.execute(text("SELECT count(*) FROM vendor_logos"))).scalar_one()
      collect = datetime.fromtimestamp(ctx.started_at / 1000, UTC).hour == VENDOR_LOGOS_COLLECT_HOUR_UTC or count == 0
      summary = await vendor_logos_run.run_vendor_logos(session, collect=collect)
      await session.commit()
  except PortStub:
    raise
  except Exception as err:
    # The route answered 500 without the error's text; the actor fails its run the same way.
    ctx.log.error("vendor logos run failed", error=str(err)[:120])  # noqa: TRY400
    raise RuntimeError("vendor logos run failed") from None
  counts = {key: value for key, value in summary.items() if key != "read"}
  ctx.log.info("vendor logos run finished", collect=collect, **counts, **(summary.get("read") or {}))
  return {"success": True, "collect": collect, **counts}


@actor(
  actor_name="parties.vendor_logos",
  priority=TaskPriority.LOW,
  cron_trigger=CronTrigger.from_crontab("20 * * * *", timezone=UTC),
  time_limit=VENDOR_LOGOS_TIME_LIMIT_MS,
  max_retries=0,
)
async def parties_vendor_logos() -> None:
  await fetch_vendor_logos()
