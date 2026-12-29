"""The SIE import invariant checks the weekly cron runs, each on a statement budget of its own (port of
src/lib/import/sie-import-invariants.ts, with the `check_sie_import_job_invariants` RPC). Every company is read: only the
cron may call them."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message, sqlstate
from api.bookkeeping import sie_duplicate_vouchers

DUPLICATE_SCAN_COMPANY_PAGE: Final = 500
_DUPLICATE_SAMPLE_LIMIT = 20

_JOB_INVARIANTS = text("""
  WITH missing_holds AS (
    SELECT j.id FROM public.sie_imports j JOIN public.fiscal_periods p ON p.id = j.fiscal_period_id
    WHERE j.job_state NOT IN ('completed', 'undone', 'failed') AND p.import_hold IS DISTINCT FROM j.id
      AND NOT (j.job_state = 'queued' AND j.supersedes_import_id = p.import_hold)
  ), stale_holds AS (
    SELECT p.id FROM public.fiscal_periods p JOIN public.sie_imports j ON j.id = p.import_hold
    WHERE j.job_state IN ('completed', 'undone', 'failed')
  )
  SELECT
    (SELECT count(*) FROM missing_holds) AS missing_holds,
    (SELECT count(*) FROM stale_holds) AS stale_holds,
    (SELECT count(*) FROM public.sie_imports WHERE job_state = 'paused') AS paused_jobs,
    (SELECT count(*) FROM public.sie_imports WHERE job_state NOT IN ('completed', 'undone', 'failed')
      AND lease_until < clock_timestamp() - interval '10 minutes') AS expired_leases,
    (SELECT to_jsonb(min(created_at)) #>> '{}' FROM public.sie_imports
      WHERE job_state NOT IN ('completed', 'undone', 'failed')) AS oldest_unresolved
""")


@dataclass(frozen=True, slots=True)
class CheckFailure:
  """Why a check could not run: the SQLSTATE (57014 is a statement timeout) for the run's summary, the message for the
  log only."""

  code: str | None
  message: str


def check_failure(error: BaseException) -> CheckFailure:
  return CheckFailure(code=sqlstate(error), message=db_message(error))


async def check_sie_import_job_invariants(session: AsyncSession) -> dict[str, Any]:
  """missing_holds: unfinished jobs whose fiscal year does not hold them. stale_holds: years still held by a finished
  job. expired_leases: unfinished jobs whose worker lease ran out more than 10 minutes ago."""
  async with session.begin_nested():
    previous = (await session.execute(text("SELECT current_setting('statement_timeout')"))).scalar_one()
    await session.execute(text("SELECT set_config('statement_timeout', '30s', true)"))
    row = (await session.execute(_JOB_INVARIANTS)).mappings().one()
    await session.execute(text("SELECT set_config('statement_timeout', :previous, true)"), {"previous": previous})
  return dict(row)


@dataclass(slots=True)
class SieDuplicateVoucherScan:
  """`duplicate_groups`: copies that hold a verifikat with an import batch, the ones the engine can still make (the
  violation); `extra_vouchers` counts the verifikat beyond the first of each. The legacy_ pair is known history from
  before imports had a batch: reported, never alerted."""

  duplicate_groups: int = 0
  extra_vouchers: int = 0
  duplicate_samples: list[Any] = field(default_factory=list)
  legacy_duplicate_groups: int = 0
  legacy_extra_vouchers: int = 0
  companies_checked: int = 0
  last_company_id: str | None = None
  finished: bool = False
  stopped: Literal["run_budget", "page_failed", "no_progress"] | None = None
  failure: CheckFailure | None = None


def _now_ms() -> float:
  return time.time() * 1000


async def scan_sie_import_duplicate_vouchers(
  session: AsyncSession, *, deadline: float, company_page_size: int = DUPLICATE_SCAN_COMPANY_PAGE, now: Callable[[], float] = _now_ms
) -> SieDuplicateVoucherScan:
  """Walk the companies in id order until the last one, a failed page or the deadline (epoch ms): no page starts after
  it. A group never spans companies, so the summed pages count what one statement over all of them would, and a scan
  that stops early says how far it got."""
  scan = SieDuplicateVoucherScan()
  while True:
    if now() >= deadline:
      scan.stopped = "run_budget"
      return scan
    try:
      page = await sie_duplicate_vouchers.check_sie_import_duplicate_vouchers(session, scan.last_company_id, company_page_size)
    except DBAPIError as error:
      scan.stopped, scan.failure = "page_failed", check_failure(error)
      return scan
    checked = int(page["companies_checked"])
    scan.duplicate_groups += int(page["duplicate_groups"])
    scan.extra_vouchers += int(page["extra_vouchers"])
    scan.legacy_duplicate_groups += int(page["legacy_duplicate_groups"])
    scan.legacy_extra_vouchers += int(page["legacy_extra_vouchers"])
    scan.companies_checked += checked
    scan.duplicate_samples += page["duplicate_samples"][: _DUPLICATE_SAMPLE_LIMIT - len(scan.duplicate_samples)]
    last = page["last_company_id"]
    advanced = checked > 0 and last is not None and last != scan.last_company_id
    if advanced:
      scan.last_company_id = last
    if page["done"]:
      scan.finished = True
      return scan
    if not advanced:
      # A page that is not the last must move on; never ask for it again.
      scan.stopped = "no_progress"
      return scan
