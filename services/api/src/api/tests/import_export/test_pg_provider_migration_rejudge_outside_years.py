"""Port of tests/pg/provider-migration-rejudge-outside-years.pg.test.ts (1 case), which ran
tests/pg/sql/provider-migration-rejudge-outside-years.sql (crm#2002): an invoice declined as outside the imported fiscal
years is judged again by a retry once more years are imported, and nothing else is.

One transaction keeps one now(), so the imports carry explicit imported_at times around it. Which skips are stale
(provider_migration_stale_year_skips) shows in the counts and in what a retry re-queues. Dropped: the script's three
has_function_privilege asserts (PLAN 4.1 step 4: no database roles).
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from api.migration_providers import service as migration
from api.parties.rpc import RpcError
from api.tests.import_export.arcim import insert_sie_import
from api.tests.import_export.provider_registers import ProviderRegisters
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UNFINISHED = {"kept": {"error": "MIGRATION_DETAIL_RETRY"}}
OUTSIDE = {"later": {"skip": "outsideFiscalYears"}}


async def test_requeues_the_invoices_declined_as_outside_the_imported_years_once_more_years_are_imported_and_nothing_else(session: AsyncSession) -> None:
  registers = await ProviderRegisters.open(session, "fortnox", "556000-0000")
  now = datetime.now(UTC)

  async def import_year(year: int, at: datetime, status: str = "completed") -> None:
    years = {"fiscal_year_start": date(year, 1, 1), "fiscal_year_end": date(year, 12, 31)}
    await insert_sie_import(session, registers.company_id, registers.user_id, status=status, imported_at=at, **years)

  async def skips() -> tuple[int, int]:
    """Skipped sales invoices, and how many of them more years have been imported for since."""
    counts = await registers.counts("salesInvoices")
    return counts["skipped"], counts["outside_years_stale"]

  async def chunk(source_id: str) -> tuple[Any, ...]:
    found = await registers.chunk(source_id)
    return found.state, found.receipt

  # The first year, imported before the register import judged anything.
  await session.execute(
    text("UPDATE sie_imports SET fiscal_year_start = '2025-01-01', fiscal_year_end = '2025-12-31', imported_at = :at WHERE company_id = :c"),
    {"at": now - timedelta(hours=1), "c": registers.company_id},
  )

  # One the import could not finish, one issued in a year not yet imported, one declined for a reason of its own.
  await registers.start("salesInvoices", scope={"start": "2025-01-01", "end": "2025-12-31"})
  await registers.page("salesInvoices", ["kept", "later", "zero"])
  await registers.commit({**UNFINISHED, **OUTSIDE, "zero": {"skip": "zeroTotal"}})
  await registers.advance(4)
  job = await registers.job_row()
  assert (job["phase"], job["state"]) == ("completed", "needs_attention")

  # No year was imported after the invoices were judged: nothing to judge again.
  assert await skips() == (2, 0)
  await registers.retry()
  assert (await chunk("kept"))[0] == "pending"
  state, receipt = await chunk("later")
  assert (state, receipt["reason"]) == ("skipped", "outsideFiscalYears")
  await registers.claim()
  await registers.commit(UNFINISHED)
  await registers.advance(4)

  # A failed import of the next year grows nothing; a completed one does.
  await import_year(2026, now + timedelta(minutes=1), status="failed")
  assert await skips() == (2, 0)
  await import_year(2026, now + timedelta(minutes=1))
  assert await skips() == (2, 1)

  # The retry hands that invoice back to the import phase as a fresh record, and leaves the other skip alone.
  await registers.retry()
  later = await registers.chunk("later")
  assert (later.state, later.target_id, later.error_code, later.receipt) == ("pending", None, None, {})
  state, receipt = await chunk("zero")
  assert (state, receipt["reason"]) == ("skipped", "zeroTotal")
  state, receipt = await chunk("kept")
  assert (state, receipt["previous_error_code"]) == ("pending", "MIGRATION_DETAIL_RETRY")
  job = await registers.job_row()
  assert (job["phase"], job["state"]) == ("import", "queued")
  assert await skips() == (1, 0)

  # The import phase does not end before the worker has judged it again. Still outside the years: declined again.
  await registers.claim()
  with pytest.raises(RpcError, match="^MIGRATION_PHASE_NOT_FINISHED$"):
    await registers.advance()
  await registers.commit({**UNFINISHED, **OUTSIDE})
  state, receipt = await chunk("later")
  assert (state, receipt["reason"]) == ("skipped", "outsideFiscalYears")
  await registers.advance(4)

  # An accepted job is not reopened by a retry, stale skips or not.
  await migration.accept_provider_migration_job(session, registers.job["id"], registers.company_id, registers.user_id)
  await registers.retry()
  assert await registers.state() == "completed"
  assert (await chunk("later"))[0] == "skipped"
  assert await registers.count("journal_entries") == 0
