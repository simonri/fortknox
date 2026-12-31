"""The arkiv crons (PLAN 4.5): Accounted's GET /api/arkiv/*/cron routes, now Dramatiq actors on the same UTC schedules
(vercel.json), each replacing its placeholder in api.worker.cron_placeholders.

- `arkiv.derive` (40 4 * * *)  expected payments against the bank, re-derivation of old agreements, company facts
- `arkiv.lint`   (10 5 * * *)  the nightly lint and the graph rebuilds

There is no request to authenticate (no CRON_SECRET) and no maxDuration. What the TS answered with a 500 raises here;
the JSON summaries are the actors' return values and their log lines. Each company runs in a savepoint, so one that
fails keeps neither half of its writes nor the run's transaction. The runs commit after each step (Accounted's writes were
a request each), so a run that raises keeps what it had written."""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_reference import get_bas_reference
from api.arkiv import repository
from api.arkiv import service as arkiv
from api.common.cron_context import CronContext, with_cron_context
from api.common.dates import today_iso_stockholm
from api.common.db import DBContext, db_context
from api.common.db_error import db_error
from api.common.switches.commitments_switch import commitments_enabled_for, commitments_rollout_configured
from api.corporate.commitments.agreements import refresh_manual_agreements
from api.documents.service import enqueue_document_job
from api.postgres import AsyncSessionMaker
from api.worker import TaskPriority, actor
from api.worker.cron_placeholders import crontab_trigger

DERIVE_MAX_COMPANIES = 50
REDERIVE_LIMIT = 100
LINT_MAX_COMPANIES = 500
MAX_GRAPH_REBUILDS = 100
"""Graph rebuilds per night; the rest rebuild on their first read."""


async def _run(name: str, run: Callable[[AsyncSession, CronContext], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
  @with_cron_context(name)
  async def wrapped(ctx: CronContext) -> dict[str, Any]:
    with db_context(DBContext(actor_type="cron", actor_label=name)):
      async with AsyncSessionMaker() as session:
        return await run(session, ctx)

  return await wrapped()


def _account_name(account: str) -> str | None:
  reference = get_bas_reference(account)
  return reference["account_name"] if reference else None


async def run_derive(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  """Compares every company's expected payments with its bank transactions (observation only), queues a fresh derivation
  for agreements older than a week so the schedule keeps rolling a year ahead, then recomputes each rollout company's
  facts. Bolaget: the agreements a person registered by hand keep their schedule rolling and are observed too, also for a
  company outside the brain rollout. One company failing never stops the others; the run raises only when every observed
  company failed."""
  today = today_iso_stockholm()
  read = await repository.derived_agreements(session)
  if read.error is not None:
    raise db_error(read.error)
  agreements = [a for a in read.rows if arkiv.is_arkiv_brain_enabled(a["company_id"])]
  companies = list(dict.fromkeys(str(a["company_id"]) for a in agreements))[:DERIVE_MAX_COMPANIES]

  totals = {"companies": len(companies), "checked": 0, "matched": 0, "missed": 0, "rederived": 0, "failed": 0}
  failed_companies: dict[str, None] = {}
  for company_id in companies:
    try:
      async with session.begin_nested():
        summary = await arkiv.observe_obligations(session, company_id, today)
      totals["checked"] += summary.checked
      totals["matched"] += summary.matched
      totals["missed"] += summary.missed
    except Exception as err:
      totals["failed"] += 1
      failed_companies[company_id] = None
      ctx.log.warning("obligations not observed", company=company_id, reason=str(err))
    await session.commit()
  for agreement in [a for a in agreements if arkiv.needs_rederivation(a["derived_at"])][:REDERIVE_LIMIT]:
    if await enqueue_document_job(session, agreement["company_id"], agreement["source_document_id"], "derive"):
      totals["rederived"] += 1
    await session.commit()

  # Bolaget: only when the rollout names a company, so the brain's pass runs exactly as before otherwise.
  manual = await _refresh_manual_companies(session, today, set(companies), ctx, failed_companies) if commitments_rollout_configured() else None

  # A listed rollout names the companies; `*` waits for the brain to open to everyone.
  rollout = arkiv.arkiv_brain_rollout()
  facts_for = [] if rollout == "all" else rollout[:DERIVE_MAX_COMPANIES]
  facts = {"companies": len(facts_for), "recorded": 0, "retired": 0, "failed": 0}
  for company_id in facts_for:
    try:
      async with session.begin_nested():
        out = await arkiv.derive_company_facts(session, company_id, today, _account_name)
      facts["recorded"] += out["recorded"]
      facts["retired"] += out["retired"]
    except Exception as err:
      facts["failed"] += 1
      failed_companies[company_id] = None
      ctx.log.warning("company facts not derived", company=company_id, reason=str(err))
    await session.commit()

  summary_line: dict[str, Any] = {**totals, "facts": facts, **({"manual": manual} if manual is not None else {})}
  ctx.log.info("arkiv derive", **summary_line)
  if failed_companies:
    # One error per run: each failure is a warning above with its reason.
    ctx.log.error(
      "arkiv derive failed for some companies",
      observeFailed=totals["failed"],
      factsFailed=facts["failed"],
      manualFailed=manual["failed"] if manual is not None else 0,
      companies=list(failed_companies)[:20],
    )
  if companies and totals["failed"] == len(companies):
    raise RuntimeError(f"arkiv derive failed for all {len(companies)} companies")
  return {"ok": True, **summary_line}


async def _refresh_manual_companies(
  session: AsyncSession, today: str, observed_by_brain: set[str], ctx: CronContext, failed_companies: dict[str, None]
) -> dict[str, int]:
  """The manual agreements of every company in the Bolaget rollout: their schedules are refreshed, and their obligations
  observed unless the brain's pass already observed the company. Fails open: a company that fails, or a failed read, is
  logged and skipped, so the brain's result stands either way."""
  out = {"companies": 0, "refreshed": 0, "checked": 0, "matched": 0, "missed": 0, "failed": 0}
  read = await repository.active_manual_agreement_companies(session)
  if read.error is not None:
    ctx.log.warning("manual agreements not read", reason=read.error["message"])
    return out
  companies = [c for c in dict.fromkeys(str(r["company_id"]) for r in read.rows) if commitments_enabled_for(c)][:DERIVE_MAX_COMPANIES]
  out["companies"] = len(companies)
  for company_id in companies:
    try:
      async with session.begin_nested():
        manual = await refresh_manual_agreements(session, UUID(company_id), today)
      out["refreshed"] += manual.refreshed
      if company_id not in observed_by_brain:
        async with session.begin_nested():
          summary = await arkiv.observe_obligations(session, company_id, today, agreement_ids=[str(i) for i in manual.agreement_ids])
        out["checked"] += summary.checked
        out["matched"] += summary.matched
        out["missed"] += summary.missed
    except Exception as err:
      out["failed"] += 1
      failed_companies[company_id] = None
      ctx.log.warning("manual agreements not refreshed", company=company_id, reason=str(err))
    await session.commit()
  return out


async def run_lint(session: AsyncSession, ctx: CronContext) -> dict[str, Any]:
  """For every company in the rollout: compares what the archive knows with the settings and the agreements, files
  findings a person can act on, and recomputes the autonomy level per document type. A company whose lint failed is one
  error per run here, with the companies named; the run raises only when every company failed."""
  rollout = arkiv.arkiv_brain_rollout()
  # With `*` in the rollout, every company; the nightly budget is one lint per company.
  companies = await repository.every_company(session, LINT_MAX_COMPANIES) if rollout == "all" else rollout
  today = today_iso_stockholm()
  results = await arkiv.lint_companies(session, companies, today)
  await session.commit()
  failed = {company_id: r["error"] for company_id, r in results.items() if "error" in r}
  linted = [r for r in results.values() if "error" not in r]
  totals = {"companies": len(companies), **{k: sum(r[k] for r in linted) for k in ("findings", "opened", "closed")}, "failed": len(failed)}
  # The lint changes what the graph shows (findings are nodes), so every linted company is stale; rebuild a budget of
  # them now.
  for company_id in companies:
    await arkiv.mark_company_graph_stale(session, company_id)
  await session.commit()
  graphs = await arkiv.refresh_stale_graphs(session, companies, MAX_GRAPH_REBUILDS, today)
  await session.commit()
  ctx.log.info("arkiv lint", **totals, graphs=graphs)
  if failed:
    ctx.log.error("arkiv lint failed for some companies", failed=len(failed), companies=list(failed)[:20], firstReason=next(iter(failed.values())))
  if companies and len(failed) == len(companies):
    raise RuntimeError(f"arkiv lint failed for all {len(companies)} companies")
  return {"ok": True, **totals, "graphs": graphs}


@actor(actor_name="arkiv.derive", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("40 4 * * *"))
async def arkiv_derive() -> dict[str, Any]:
  return await _run("arkiv.derive", run_derive)


@actor(actor_name="arkiv.lint", priority=TaskPriority.LOW, cron_trigger=crontab_trigger("10 5 * * *"))
async def arkiv_lint() -> dict[str, Any]:
  return await _run("arkiv.lint", run_lint)
