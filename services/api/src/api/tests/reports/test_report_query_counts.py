"""Port of src/lib/reports/__tests__/report-query-counts.test.ts: what one årsredovisning and one SIE export cost in trial balances and
reads over three years of books, pinned so that a trial balance rebuilt per section, or the year before walked line by line again,
shows up here."""

import re
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.closing import service as closing
from api.reports import service as reports
from api.reports import sie_export
from api.tests.closing.pg_books import seed_report_books
from api.tests.fixtures.report_books import report_books
from api.tests.reports.conftest import Books
from api.tests.reports.ledger_rows import store_ledger
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Reads = list[tuple[str, int]]


@pytest.fixture
def reads(session: AsyncSession) -> Iterator[Reads]:
  """Each statement that reads a table, with the rows it returned."""
  sent: Reads = []

  def record(_conn: Any, cursor: Any, statement: str, *_: Any) -> None:
    if re.search(r"\bFROM\s", statement):
      sent.append((statement, cursor.rowcount))

  engine = session.get_bind().engine
  event.listen(engine, "after_cursor_execute", record)
  yield sent
  event.remove(engine, "after_cursor_execute", record)


async def test_one_arsredovisning_builds_each_trial_balance_once(session: AsyncSession, reads: Reads, monkeypatch: pytest.MonkeyPatch) -> None:
  """The PDF model and the iXBRL input together, on one read of the chart."""
  trial_balance = AsyncMock(wraps=reports.generate_trial_balance)
  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
  company = await seed_report_books(session, report_books("aktiebolag"))
  session.expire_all()
  reads.clear()
  model = await closing.build_canonical_annual_report(
    session, company.company_id, str(company.ids["fp-2025"]), generated_at="2026-02-01T10:00:00.000Z", today_iso="2026-02-01"
  )
  assert model["ixbrl"] is not None
  built = sorted((str(call.args[2]), call.kwargs["closing_entry"]) for call in trial_balance.await_args_list)
  years = [str(company.ids[year]) for year in ("fp-2023", "fp-2024", "fp-2025")]
  assert built == sorted((year, mode) for year in years for mode in ("include", "exclude-final"))
  assert sum("chart_of_accounts" in statement for statement, _ in reads) == 1
  assert sum("SELECT b.bucket" in statement for statement, _ in reads) == 6
  # Accounted's 49 counts a trial balance's RPC as one read; here it is the SQL of the function, three reads or four.
  assert len(reads) == 59


@pytest.mark.parametrize("prior_year_vouchers", [0, 2_500])
async def test_one_sie_export_reads_the_year_before_as_sums_whatever_its_size(
  books: Books, reads: Reads, prior_year_vouchers: int, monkeypatch: pytest.MonkeyPatch
) -> None:
  trial_balance = AsyncMock(wraps=sie_export.generate_trial_balance)
  monkeypatch.setattr(sie_export, "generate_trial_balance", trial_balance)
  await books.session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), {"c": books.company_id})
  ids = await store_ledger(books, report_books("aktiebolag", prior_year_vouchers=prior_year_vouchers))
  reads.clear()
  options = {"fiscal_period_id": ids["fp-2025"], "company_name": "Bokföringsexempel", "org_number": "5566778899"}
  await sie_export.generate_sie_export(books.session, books.company_id, options)
  assert trial_balance.await_count == 1
  assert sum("chart_of_accounts" in statement for statement, _ in reads) == 1
  assert len(reads) == 21
  # The current year's, the IB verifikat's and the resultatavslut's lines, not those of the vouchers of the year before.
  assert 0 < sum(rows for statement, rows in reads if "journal_entry_lines" in statement) < 100
  assert 0 < sum(rows for statement, rows in reads if "journal_entries" in statement) < 100
