"""The verifikat matcher run that follows a completed SIE import (#2835; port of src/lib/import/sie-post-import-sweep.ts).

The bank side sweeps when bank rows arrive into a year that holds imported verifikat. This is the opposite order: verifikat
arriving into a year that holds unlinked bank rows, as every replacement import does. Without it those rows look unbooked,
one click from a double booking. It is the bank side's own sweep under the same rule, and links the bank row only, never a
journal entry.

It runs after the import has completed, since a batch that holds its year refuses bank links to it, so it can never fail the
import. The receipt on sie_imports.bank_sweep (claimed, then recorded) makes it single-flight: a run that dies leaves a
stale claim, which run_pending_sie_bank_sweeps takes over from the worker cron. Rerunning is safe, since only rows still
unlinked are read."""

import re
from collections.abc import Mapping
from contextlib import suppress
from datetime import date, datetime
from typing import Any, Final

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message
from api.reconciliation import unattended_sweep
from api.sie import job_contract
from api.sie import job_rpc as rpc
from api.sie.job_worker import runs_sie_jobs

type Job = Mapping[str, Any]
type Receipt = dict[str, Any]

log = structlog.get_logger("sie-post-import-sweep")

_BUDGET_MS: Final = 240_000
_MARGIN_MS: Final = 10_000
_PENDING_LIMIT: Final = 10
_DAY: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _about(job: Job) -> dict[str, str]:
  return {"companyId": str(job["company_id"]), "importId": str(job["id"])}


def iso_day(value: Any) -> str | None:
  """isoDay: a date column or a manifest's text as YYYY-MM-DD."""
  if isinstance(value, datetime):
    return value.date().isoformat()
  if isinstance(value, date):
    return value.isoformat()
  day = _DAY.match(value) if isinstance(value, str) else None
  return day.group() if day else None


def _fiscal_year(job: Job) -> tuple[str, str] | None:
  """The import's year: its columns, else the year its manifest was sealed with."""
  sealed = ((job.get("manifest") or {}).get("input") or {}).get("fiscalYear") or {}
  start = iso_day(job.get("fiscal_year_start")) or iso_day(sealed.get("start"))
  end = iso_day(job.get("fiscal_year_end")) or iso_day(sealed.get("end"))
  return (start, end) if start and end else None


async def _sweep(session: AsyncSession, job: Job) -> Receipt:
  year = _fiscal_year(job)
  nothing = unattended_sweep.UnattendedSweepResult()
  if year is None:
    return {**unattended_sweep.to_sweep_summary(nothing), "skipped": "no_fiscal_year"}
  start, end = year
  # Most imports land in a company without a single unlinked bank row: SIE first, the bank later.
  open_rows = await session.scalar(
    text("SELECT count(*) FROM open_bank_rows WHERE company_id = :c AND date BETWEEN :start AND :end"),
    {"c": rpc.uid(job["company_id"]), "start": date.fromisoformat(start), "end": date.fromisoformat(end)},
  )
  if not open_rows:
    return {**unattended_sweep.to_sweep_summary(nothing, date_from=start, date_to=end), "skipped": "no_unlinked_bank_rows"}
  result = await unattended_sweep.run_unattended_reconciliation_sweep(session, job["company_id"], rpc.job_actor(job), date_from=start, date_to=end)
  return unattended_sweep.to_sweep_summary(result, date_from=start, date_to=end)


async def sweep_bank_rows_after_sie_import(session: AsyncSession, job: Job) -> Receipt | None:
  """sweepBankRowsAfterSIEImport: claim, sweep, record, each in a transaction of its own on the worker's session. The
  receipt, or None when there was nothing to do (not a completed import, or claimed by another run) or it failed, which
  leaves the claim for the cron. Never raises."""
  if job["job_state"] != "completed" or (job["job_kind"] or "import") != "import":
    return None
  claimed = False
  try:
    if not await rpc.claim_sie_import_bank_sweep(session, job["company_id"], job["id"]):
      return None
    await session.commit()
    claimed = True
    receipt = await _sweep(session, job)
    await session.commit()
  except Exception as error:
    with suppress(Exception):
      await session.rollback()
    # An error, not a warning: the import is complete, but its bank rows stay in Att bokföra. A claim taken goes stale and
    # the cron retries it, up to the last attempt; a failure before the claim spent none.
    attempt = ((job.get("bank_sweep") or {}).get("attempt") or 0) + 1 if claimed else None
    log.exception(
      "post-import bank sweep failed; the import itself is unaffected",
      alert=True,
      **_about(job),
      claimed=claimed,
      attempt=attempt,
      retried=attempt is None or attempt < rpc.SIE_BANK_SWEEP_MAX_ATTEMPTS,
      error=db_message(error),
    )
    return None

  try:
    await rpc.record_sie_import_bank_sweep(session, job["company_id"], job["id"], receipt)
    await session.commit()
  except Exception as error:
    with suppress(Exception):
      await session.rollback()
    # The links are written; the stale claim makes the cron run the sweep again, now over next to nothing.
    log.warning("post-import bank sweep ran but its receipt was not recorded", **_about(job), message=db_message(error))
  if receipt["auto_linked"] or receipt["suggested"] or receipt["errors"]:
    counts = {"autoLinked": receipt["auto_linked"], **{key: receipt[key] for key in ("suggested", "unmatched", "errors")}}
    log.info("post-import bank sweep", **_about(job), **counts)
  return receipt


async def _with_fiscal_year_source(session: AsyncSession, row: Job) -> Job | None:
  """The row with its manifest when its year columns are empty; None when that read fails, and the next run tries again."""
  if iso_day(row["fiscal_year_start"]) and iso_day(row["fiscal_year_end"]):
    return row
  try:
    manifest = await session.scalar(text("SELECT manifest FROM sie_imports WHERE id = :i AND company_id = :c"), {"i": row["id"], "c": row["company_id"]})
  except Exception as error:
    await session.rollback()
    log.warning("pending post-import bank sweep could not read its manifest", **_about(row), message=db_message(error))
    return None
  return {**row, "manifest": manifest}


async def run_pending_sie_bank_sweeps(session: AsyncSession, *, budget_ms: float = _BUDGET_MS, limit: int = _PENDING_LIMIT) -> dict[str, int]:
  """runPendingSIEBankSweeps: finish the sweep of the imports completed in the last day without a finished receipt. The
  claim decides who runs; this only nominates. `{considered, swept}`; never raises."""
  considered = swept = 0
  if not runs_sie_jobs():
    return {"considered": considered, "swept": swept}
  deadline = job_contract.now_ms() + min(budget_ms, _BUDGET_MS) - _MARGIN_MS
  try:
    # Every minute, and nearly every row found is done already: the manifest, some 15 KB a row, is left out.
    found = await session.execute(
      text("""
        SELECT id, company_id, user_id, execution_actor_id, job_state, job_kind, fiscal_year_start, fiscal_year_end, bank_sweep
          FROM sie_imports
         WHERE job_state = 'completed' AND job_kind = 'import' AND imported_at >= clock_timestamp() - interval '24 hours'
         ORDER BY imported_at LIMIT 200
      """)
    )
    pending = [dict(row) for row in found.mappings() if not row["bank_sweep"] or row["bank_sweep"].get("state") == "running"]
    for row in pending[:limit]:
      if job_contract.now_ms() > deadline or not runs_sie_jobs():
        break
      considered += 1
      job = await _with_fiscal_year_source(session, row)
      if job is not None and await sweep_bank_rows_after_sie_import(session, job) is not None:
        swept += 1
  except Exception as error:
    with suppress(Exception):
      await session.rollback()
    log.warning("pending post-import bank sweeps could not be listed", message=db_message(error))
  return {"considered": considered, "swept": swept}
